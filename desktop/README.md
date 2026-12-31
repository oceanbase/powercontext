# PowerContext Desktop preview

Internal Windows, macOS, and optional Ubuntu 24.04 Linux preview for [#1654](https://github.com/oceanbase/powercontext/issues/1654), following RFC #1455. It provides a packaged Tauri 2 shell with Home, Memories, Services & Agents, and bilingual Settings with light, dark, and system themes. Connection profiles, explicit activation, identity/readiness checks and exact Scope selection are implemented. Shared note saving, bounded FTS search and exact-version reading are implemented; release qualification remains open.

See [中文说明](README.zh.md) and the [security boundary](SECURITY.md). This is not a supported or signed release, and does not close #1654 or #1428.

## Local Server preparation

Overview remains the initial page. Its **Get started with PowerContext** guide offers **View local setup** and **Add connection**. Local setup opens and focuses the same **Settings & diagnostics → Local Server** preparation page; installation and recovery remain unavailable in this preview pending [#2306](https://github.com/oceanbase/powercontext/pull/2306). Adding a connection opens the existing editor. A saved-profile selector opens the exact selected profile for review, checking and explicit activation.

After activation, the guide opens the shared exact-Scope picker and continues to Memories only after an explicit successful selection. With a selected Scope, it displays the actual connection and full `scope_id`, opens the existing save/search/exact-read/copy workspace, and explains unavailable operations. The three steps describe the journey; they do not track first-memory completion, usage counts or a complete inventory. **Dismiss guide** collapses the tutorial while preserving next actions and recovery; **Revisit guide** restores it. This preference lasts only until Desktop closes. Keyboard focus, existing draft-discard guards, English/Chinese and theme settings apply to these entries.

In disconnected Memories, **Set up locally** opens and focuses **Settings & diagnostics → Local Server**; **Connect an existing Server** opens the existing connection editor. Selecting either path does not install software, activate a connection, run diagnostics or probe readiness.

The Local Server guidance is also available by opening Settings directly, including when native state is loading or unavailable. It explicitly marks Desktop installation, recovery and service management as unavailable; that status makes no claim about an actual local installation or running service. Settings stays at the bottom of the sidebar.

Prepare a Server independently using [Install and run](../docs/en/docs/get-started/install-and-run.md) and [Deploy the Server](../docs/en/docs/operate/deploy-server.md), observing their platform limits. Confirm the actual address and authentication mode, then save and explicitly check and activate the connection and select an exact Scope. A running Server alone does not establish Desktop compatibility; Desktop verifies Server protocol, capabilities, and connection identity before enabling operations. Existing independently running Servers do not need to be reinstalled. The in-app Usage help provides a copyable address for this guide.

## Run the installed preview

Download and extract `desktop-windows-internal-unsigned` from a successful **Desktop validation** Actions run on this branch. The current package is unsigned and intended for internal validation.

Install it, then open **PowerContext Desktop** from the Windows Start menu. Vite, Python and a local Server are not prerequisites for launching the installed UI. Without a Server, the shell and settings remain available. Use the commands below for development mode.

Uninstall Desktop through Windows **Installed apps**. Uninstallation does not manage the independent Server, business database or Agent configuration; removing Server data is not part of removing Desktop.

Repeated launches activate the existing window for this channel. Profile storage is exclusively owned until the application exits, preventing concurrent instances from overwriting saved connections. Late save completions cannot clear the unsaved-input warning of a new editor or Scope.

## Run the installed Linux preview

The Linux package is an optional Ubuntu 24.04 qualification target. It is intended for an actual GNOME login session on Wayland or X11, not Xvfb or a browser-only test. The package uses the current user's desktop session and does not install a system-level systemd unit. The acceptance harness uses `sudo -n` only for temporary package installation and removal; it must not replace an existing Desktop installation.

From the repository root, run the installed UI partial acceptance after building or obtaining one Debian package:

```sh
uv run --locked python desktop/tests/installed_linux_ui.py \
  --package "desktop/src-tauri/target/release/bundle/deb/PowerContext Desktop_0.1.0_amd64.deb" \
  --session-type wayland \
  --version 0.1.0 \
  --output build/linux-installed-ui-wayland.json
```

Use `--session-type x11` in an X11 GNOME login. To exercise an upgrade, pass an earlier locally built Beta package with `--previous-package`; without it, the report explicitly records that upgrade was not tested. The harness seeds a real saved connection profile and an independent SQLite Server record, checks their supported reads before and after the upgrade, launches the installed Tauri application through `tauri-driver` and the selected `WebKitWebDriver`, captures evidence outside the temporary fixture directory, then removes the package and checks persistence again. To exercise connection, exact Scope selection, and memory save/search/exact read in the normal installed product, supply `--product-server-wheel` with a wheel built for the current Desktop API contract. The harness verifies the wheel and contract manifest before installation. Do not click the window while the harness is running. This is not full #2111 qualification: packaged clipboard paste-back, observation views, personal setup, accessibility and layout checks remain open. A partial report must not be used to close #2111.

## Build on Windows

Use Windows 11 x64, Visual Studio C++ Build Tools with a Windows SDK, Node **24.14.1**, pnpm **11.13.1**, Rust **1.95.0 MSVC**, **JDK 11 or newer with `java` available on `PATH`**, and Evergreen WebView2. The frontend's Windows build target is Edge 111, corresponding to the Chromium 111 baseline of Tailwind CSS v4. `desktop/.mise.toml`, `rust-toolchain.toml`, `pnpm-lock.yaml` and `src-tauri/Cargo.lock` pin the tools and dependencies independently of Python and the website.

The OpenAPI Generator used by `generate` and `generate:check` runs on Java. On the first run, `openapi-generator-cli` may download the pinned generator JAR from Maven Central, so the first generation or drift check requires network access. Subsequent runs can reuse the downloaded JAR.

Some machines default to Rust's GNU host. In PowerShell, explicitly select the pinned MSVC host for this process:

```powershell
rustup toolchain install 1.95.0-x86_64-pc-windows-msvc --profile minimal --component clippy --component rustfmt
$env:RUSTUP_TOOLCHAIN = '1.95.0-x86_64-pc-windows-msvc'
pnpm --dir desktop install --frozen-lockfile
pnpm --dir desktop desktop:dev
```

From the repository root:

```powershell
pnpm --dir desktop lint
pnpm --dir desktop typecheck
pnpm --dir desktop test
pnpm --dir desktop build
pnpm --dir desktop ipc:check
cargo fmt --manifest-path desktop/src-tauri/Cargo.toml --check
cargo clippy --locked --manifest-path desktop/src-tauri/Cargo.toml --all-targets -- -D warnings
cargo test --locked --manifest-path desktop/src-tauri/Cargo.toml
pnpm --dir desktop desktop:build
```

`build` produces UI assets only. `desktop:build` produces the release executable and current-user NSIS installer under `desktop/src-tauri/target/release/bundle/nsis/`. No Python, private HTTP server, or Vite process is embedded or started by the installed application. Closing the window exits Desktop.

The unsigned installer is for internal verification. If WebView2 is absent, its configured download bootstrapper needs network access and may require the user to complete Microsoft installation prerequisites. The absent-runtime and standard-user cases require a disposable Windows environment; never remove a developer's WebView2 to simulate them.

## Connect an existing Server

Choose **Connect an existing service** on Home or in **Services & Agents**. Enter the service address and choose its authentication mode. Use HTTPS for remote services and a literal loopback address for local HTTP. Desktop automatically discovers the Server protocol, capabilities, and connection identity when checking the connection. Bearer credentials can stay in the system vault or be limited to the current session.

For a new HTTPS connection to a service that uses a private CA, open **Advanced settings** and paste the PEM CA certificate from your administrator. Desktop trusts the certificate alongside system certificates for this connection and still verifies the hostname. Leave the field empty to use the system trust store alone.

Quick Connect opens the default space when available. If the service permits exact space lookup but does not expose an accessible default, choose an authorized space in the top bar. The Desktop application verifies the Server protocol, capabilities, target identity, and credentials before enabling supported operations.

Saved profiles remain available after you quit Desktop. When you reopen it, Desktop automatically restores the last space when the saved endpoint, Server deployment (`server_id`), signed-in identity, and space access still match. If the service is temporarily unreachable, Home offers **Retry**. If only space access has changed, Desktop keeps the verified service active so you can choose another space from the top bar. If the service identity has changed or cannot be verified—including expired session-only credentials or edited profiles—Home explains why confirmation is needed and lets you confirm a saved service with **Use this connection** or open **Manage connections** before selecting a space.

To change a saved remote address, choose **Edit connection** from the same menu. For Bearer connections, enter the credential for the new address. Saving the edit ends the active context for that connection. Use the edited connection and select a space before writing again.

## Find a memory space by name

On **Home** or **Memories**, open the space picker next to the service name in the top bar. Type a continuous part of a name in **Search by space name**. For example, `ase Ass` finds `Release Assistant` even when the space is beyond the first 50 entries. The service searches titles across pages. **Load more spaces** continues the same search. Clearing the field returns to the first page of the unfiltered list.

Compare the IDs under matching names. Use `↑` and `↓` to highlight a space, then press `Enter` to open it. **Load more spaces** highlights the first added result. If you move the highlight while results are loading, it stays with the ID you chose. The check mark identifies the current space. Press `Esc` to close the picker without switching.

If the initial search fails, use `Tab` to reach **Retry**. If Desktop reports an interrupted connection after you close the picker, choose **Retry read** to return to your space. If listing is unavailable, **Select space by ID** still works when the service allows exact lookup. Enter the full ID of a space you can access.

## Save, search, edit, forget, and read a memory

Open **Memories** to browse the selected space. Use **Status** to filter and **Load more memories** to continue. Keyword search returns up to ten in-use memories. Open any row to read the exact revision, use **Copy content** to copy the text, and expand **Revision details** to copy its citation. **Memory sources** lists attached references. To save, choose **Record memory** and confirm the service and space. When supported by the active connection, use **Edit** to save a new revision with an `If-Match` precondition or **Forget** to remove the memory from active recall while preserving historical revisions. When editing, **Keep the existing summary** preserves the current label. Desktop leaves it unchecked when the summary matches the default prefix of the old text. Check it to retain a matching custom label, or clear it to regenerate the summary from the new text. If a write has an unknown outcome, search the original space to check its state before trying again.

## Explicit readiness and connection identity

Saving, checking, activating, refreshing and ordinary Scope/Memory operations do not probe model or dependency readiness.
After checking a saved profile, **Probe readiness** explains and performs the optional diagnostic explicitly. Its timestamp
is separate from the connection check. A failed probe does not grant or revoke business permissions, activate a profile,
change the Scope, or discard input. While a probe is pending, independently authorized Scope and Memory operations remain
available, including after leaving Connections. Its diagnostic error stays associated with the probed profile revision.
Opening a page and reopening Desktop do not run this action.

The public `get_connection_identity` operation reports the actual deployment, request Principal, authentication state
and Access mode without readiness probes or `server.observe`. Anonymous loopback profiles require verified
`get_connection_identity` evidence showing explicit disabled authentication/Access with no Principal. A generic 503,
selected no-token profile, or previous readiness result cannot establish anonymous identity. Older Servers without
`get_connection_identity` require an upgrade. Identity/authentication failures do not fall back. Changes to
deployment, Principal, authentication or Access mode invalidate the active context. Denied capability observations
remain independent of individually authorized Memory operations.

## Current-Scope inventory and usage

The usage cards on **Home** show statistics for the current space when the active connection supports them.
The view displays the Server timestamp, Scope coverage, inventory snapshot,
recorded UTC model usage and recall token estimates. Missing token counts remain
**Unknown**; estimates are not billing savings or quality scores. Every chart has
an equivalent table and keyboard-scrollable region. A statistics error does not
disable independent Memory actions. See the [developer contract](../docs/en/development/desktop-statistics.md).

## Native discovery results

Connection checks call the public `get_server_info` and `get_capabilities` operations through the existing native transport. `CheckReport.discovery` reports `supported`, `missing`, `denied`, `unavailable`, `invalid`, or `incompatible`, the observed Server metadata, safe errors, and per-operation `supported`/`attemptable`/`unsupported`/`unverified` results with reasons. Compatible discovery minor versions accept additional optional fields in the response and its nested version/feature objects.

Compatibility is determined directly from the Server's advertised protocol metadata, feature contracts, capabilities, and `get_connection_identity` verification rather than a static compatibility table. A discovery 404, 401, 503, malformed response, or incompatible product/major version fails closed without enabling business operations. Missing feature groups, unsupported feature versions, missing capabilities, and absent operation IDs restrict the affected operations. Discovery metadata never grants authorization or attests a remote binary.

Verified connections require `get_connection_identity`; a missing advertised identity operation cannot downgrade to Principal-only checks. When an authenticated user lacks `server.observe` and receives a 403 on `get_server_info`, a succeeding `get_connection_identity` check marks independently authorized operations as `attemptable`. Only the verified identity operation enters `supportedOperations` in that case. A capabilities observation denied with 403 permits an independent attempt. Other capability lookup failures leave full-text search, Atomic Memory listing, exact revision reads, state reads, editing and forgetting unavailable until a successful recheck. Scope listing/default lookup/selection, Memory operations and statistics revalidate deployment, Principal, authentication and Access mode through `get_connection_identity` before dispatch and before returning private results. Changed or failed identity clears the active context, invalidating Scope selections, cursors and pending reads. Reconnect explicitly to establish a new context. Package version changes alone do not change deployment identity.

Submitted writes retain their original endpoint, `serverId`, Principal, Scope and generation. If the post-write identity check fails, a successful HTTP reply is treated as an unknown outcome: private bodies/references are withheld and the write is never automatically replayed. The original deployment is shown in write recovery feedback. The submitted input survives that disconnection as a read-only recovery draft in the current window, with explicit copy/discard actions; it is never inserted into a new target's form or persisted. Closing the window loses it. Confirmed navigation discards it, and a late response cannot restore an explicitly discarded draft. A late write cannot invalidate a newly activated context. A failed connection recheck removes the previous cached report instead of leaving old verification visible.

Desktop retains each submitted input in application memory from the start of the native call, independently of the form. An automatic disconnection during a concurrent read therefore leaves a read-only copy even while the write is pending. Recovery distinguishes pending, unknown, rejected and attempts without a receipt. A retry does not discard earlier uncertain input, including when that retry fails before its mutation reaches the Server. Each attempt has its own local identity: only a successful receipt clears its input, rejected saves keep their text for explicit recovery, and explicit discard removes only the selected copy (or all copies when confirming navigation). Late receipts cannot restore discarded inputs or clear another attempt. Inputs are limited to 8192 UTF-8 bytes per attempt; copies remain for pending, uncertain or rejected attempts until success, explicit discard or window close. They contain user input and observed original-target metadata, not returned private Server bodies, and are never replayed or persisted.

These checks observe identity around requests; the public mutation contract has no conditional Server-identity precondition. They cannot atomically prevent an endpoint from changing between identity verification and dispatch, or detect a replacement that changes back between observations. Discovery does not attest binary identity. Connection checks and ordinary identity revalidation do not probe readiness; the separate diagnostic action is explicit.

Connections displays discovery separately from the compatibility verdict, including observation-only 403 denial and the reason for an incompatible product or major version. Other failed discovery checks keep business operations unavailable until the connection or service is corrected and explicitly rechecked. A pending readiness probe does not block checking or activating another connection; switching context invalidates the old diagnostic result without promising to stop work already running on the Server.

Desktop checks each operation separately. Editing requires `replace_artifact`. Forgetting requires both `get_atomic_memory_state` and `change_atomic_memory_lifecycle`. A verified connection may try operations listed in `supportedOperations` or marked `attemptable` by discovery. An unavailable action explains missing features, unsupported feature versions, or missing operation support. Independently supported actions remain usable, and Overview shows availability for each Memory feature. Native request-time authorization and compatibility checks remain authoritative.

## Contracts and resources

`pnpm --dir desktop generate` derives TypeScript schemas, the reviewed seventeen-operation manifest, and the Rust wire models from `openapi/powercontext.yaml`; `generate:check` detects drift, including a normalized contract SHA-256. The OpenAPI Generator CLI version is pinned in `desktop/openapitools.json`, and the limited Rust customization lives in `desktop/scripts/openapi-generator/rust/`. Generated `src-tauri/src/transport/wire.rs` must not be edited by hand: after changing the contract or generator template, run `pnpm --dir desktop generate`, then run `pnpm --dir desktop generate:check` in CI. Typed Rust adapters consume that generated manifest and generated wire schemas. No public route is independently handwritten in the application. The manifest is not an IPC permission grant.

`cargo run --locked --manifest-path desktop/src-tauri/Cargo.toml --example export_ipc` derives the TypeScript IPC request/receipt/error types from Rust. `ipc:check` verifies them. IPC exposes typed connection, Scope, memory and diagnostic operations to the main window only; no generic fetch, shell, file, database or secret-read command is granted.

The canonical brand source is `website/assets/powercontext-color.png`, which is read directly without running the website. `pnpm --dir desktop icons` extracts its square mark and uses the pinned Tauri CLI to derive the Windows icon; `icons:check` verifies all three generated assets against the canonical source. UI SVGs originate from the repository's Desktop design assets and are promoted into `ui/src/assets/` for reproducible builds. They are project resources under the repository Apache-2.0 license.

## Native credential feasibility

```powershell
cargo run --locked --manifest-path desktop/src-tauri/Cargo.toml --example credential_probe
```

This explicit probe creates a uniquely named synthetic credential in the Desktop credential namespace, loads it in another process and deletes it. It never reads another application's credential or prints a secret. Normal tests simulate unavailable storage and require an explicit session-only choice; a native-store failure never downgrades a persistent request or writes the secret to profile JSON. Do not treat the probe as end-to-end S2 credential-form verification.

The Windows CI workflow runs on PRs and the preview branch, verifies native vault persistence, builds an unsigned internal installer, and tests Chinese-path installation/uninstallation on its disposable runner. CI and mocked IPC tests do not prove clean-machine installation, notification activation, independent service login or Agent capture/recall.

## Service and Agent checks

In **Services & Agents**, select **Check connection status** on a saved service. Desktop checks Server discovery, liveness, access identity, and capabilities over HTTP. Agent connection verification currently shows simulated results for the preview.

## Windows installer smoke test

Windows GitHub Actions builds an unsigned NSIS installer and installs it in a temporary path containing Chinese characters. A matching Microsoft-signed WebDriver checks that the packaged WebView2 renders the first-run page. The runner then uninstalls Desktop and checks that a file outside the installation directory is intact.

Connection, memory save, search, and exact readback are covered by the separate [native SQLite Server probe](tests/real_server.py), which verifies Desktop against a real Server wheel using live discovery and `get_connection_identity`.

## Build on macOS

The Desktop app requires macOS 15.0 or later. Its frontend targets the
[Safari 18 WebKit generation](https://webkit.org/blog/15865/webkit-features-in-safari-18-0/) included in
macOS 15.0, which meets [Tailwind CSS v4's Safari 16.4 baseline](https://tailwindcss.com/docs/compatibility#browser-support).

For development, use macOS 15.0 or later, Xcode Command Line Tools (`xcode-select --install`), Node **24.14.1**,
pnpm **11.13.1**, Rust **1.95.0**, and **JDK 11 or newer with `java` available on `PATH`**.
Build on the target architecture (Apple Silicon or Intel).

`generate:check`, included in `lint` and `build`, runs the Java OpenAPI Generator. The first run
may download its pinned JAR from Maven Central and requires network access; later runs can reuse it.

```sh
cd desktop
pnpm install --frozen-lockfile
pnpm desktop:dev
# Or build the app bundle and disk image:
pnpm desktop:build
```

The app is in `src-tauri/target/release/bundle/macos/`; the installer is in
`src-tauri/target/release/bundle/dmg/`. Open the DMG and drag the app to Applications.
To update, quit Desktop and replace it in Applications using the new DMG.
Launch **PowerContext Desktop**. An independent Server is required for memory operations.
Persistent Bearer credentials use macOS Keychain; session-only storage remains an explicit option.
Removing the app does not remove Server data or Keychain credentials. Remove saved connection profiles
in the app first if their credentials must also be deleted.

Builds are unsigned internal previews. Developer ID signing, notarization, clean-machine Gatekeeper,
accessibility, actual IME input and installed-app Keychain prompts require separate qualification.
The macOS CI jobs test Apple Silicon and Intel builds; their existence is not evidence of a passed run.
See the [macOS qualification procedure](../docs/en/development/desktop-delivery-plan.md#macos-internal-preview)
for installed checks on the minimum version under [#2109](https://github.com/oceanbase/powercontext/issues/2109).
