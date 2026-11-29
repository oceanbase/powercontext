# PowerContext Desktop preview

Internal Windows and macOS preview for [#1654](https://github.com/oceanbase/powercontext/issues/1654), following RFC #1455. It provides a packaged Tauri 2 shell with Home, Connections, My memories, Chinese/English settings, semantic light/dark/system themes and honest disconnected states. Connection profiles, explicit activation, identity/readiness checks, exact Scope selection and local diagnostics are implemented. Shared note saving, bounded FTS search and exact-version reading are implemented; release qualification remains open.

See [中文说明](README.zh.md), [security boundary](SECURITY.md), and [validation guide](VALIDATION.md). This is not a supported or signed release, and does not close #1654 or #1428.

## Observation

The sidebar provides Overview, Connections, Memories, and Observation, with Settings & diagnostics at the bottom. Overview is the initial page. Observation contains Runtime state, Current-Scope inventory & usage, and This session tabs. Inventory & usage hosts the qualified Statistics view; This session reads native session observations. Opening the page or switching tabs does not run connection checks or local diagnostics. English/Chinese and existing theme settings apply to Observation.

**Observation → Runtime state** shows the selected Server's liveness and available capabilities, with separate UTC
snapshots and process-level Memory extraction history. Refresh does not probe models. **Probe readiness** is a separate,
explicit action for a qualified connection with current observation access; it may contact configured dependencies.
Local Ops inspection and registered CLI diagnostics describe this computer and work independently of the remote Server.
Installation, recovery and service changes belong in **Local Server settings**. Local states are shown only when the
native service manager or helper reports them; an unreachable HTTP endpoint does not establish that a service is stopped
or starting.

The native host collects a bounded, in-memory window of HTTP requests and Memory/Scope user operations independently of page navigation. Trusted typed IPC provides an allowlisted summary, reset and safe JSON preview. The window retains at most 512 terminal records; it preserves cancellation and unknown-write outcomes and contains no content or target identities. See the [session observation contract](../docs/en/development/desktop-session-observations.md) for measurement units, coverage, reset and failure isolation. This session shows separate request/action counts, outcomes and millisecond latency, UTC snapshot/retention coverage, manual refresh and confirmed reset. **Preview safe diagnostic summary** opens the exact native text; copying is a separate explicit action with feedback and selectable text for manual recovery. Leaving the view or changing context closes its preview and discards late UI responses.


Local setup and operations have a separate bounded diagnostic table with safe phases, unchanged Ops outcomes,
error codes and supported opaque operation references. These snapshots are included in explicit safe preview/copy,
with independent retention/loss coverage, and contribute no HTTP or Memory/Scope action latency.

## Shared feedback and current context

Every page uses the same loading, empty, unavailable and error presentation. Loading local state is distinct from being disconnected; a local-state failure offers **Reload local state**, without probing Server readiness. Empty search results mean no matches for that query, not an empty Scope inventory.

Errors explain the affected operation and recovery. Read failures offer an explicit retry; exact reads retain the original Artifact revision. An expired Scope cursor restarts from the first page. Credential, permission and compatibility failures explain the required configuration or authorization change. Save failures keep the draft; unknown writes retain their original target and require the existing confirmation before another submission. Writes are never replayed automatically. Local diagnostic failures offer a retry of the same selected local check and do not indicate remote unavailability.

Draft discard, connection removal and resubmission after an unknown write use an application-owned confirmation dialog in both languages. Cancel is focused initially; Escape or the backdrop cancels, Tab remains within the dialog, and confirming performs only the requested action. The same modal behavior applies to Scope selection. Closing Scope selection restores its actual trigger, or the page heading when that trigger is unavailable.

The global bar shows the active connection, full Server address, Scope title and complete `scope_id` on every page. Identically named Scopes remain distinguishable. Identity, compatibility, liveness and readiness are separate facts; the latest check for the active configuration revision supplies the displayed facts and check time. A healthy Server does not grant operation permissions. Addresses and IDs wrap in small windows. The connection menu supports arrow keys, Home/End and Escape; the Scope dialog constrains focus and restores it when closed.

Settings & diagnostics includes bilingual usage guidance, a locale-specific documentation address and a fixed issue-report address. Copy actions report success or failure; the read-only address fields select their text on focus for manual copying. Help is available without a Server or native connection state. The displayed Desktop version comes from the native host and is Unknown if unavailable.

While a connection operation is pending, a global message remains visible across page changes. You can browse other pages, but Memory editing, saving, searching, exact reads and Scope switching pause until the operation and its native-state refresh finish. This prevents a late activation result from clearing text entered against the old Scope. Once the operation completes, explicitly select an exact Scope if needed. Existing draft confirmations and unknown-write protections continue to apply.

Selecting a saved profile in the global connection menu opens that exact configuration in the editor, including when Connections is already open. Leaving an unsaved editor or Memory draft requires the existing discard confirmation; cancelling preserves the current editor and text. Selecting a configuration never checks or activates it. Explicitly reselecting the same profile after confirming discard reloads its saved values.

Scope selection also keeps an application-wide pending state. Escape, the close button and the backdrop can close the dialog, but do not cancel an accepted native selection. Memory editing and further Scope switching stay paused until it finishes. Closing a dialog whose trigger is disabled returns focus to the page heading. A late result still updates authoritative native state, while it cannot clear a new connection editor's draft guard. Failures after the dialog has closed appear in the shared error feedback.

## Existing Server connection journey

Saving, checking and activating a profile are separate actions with distinct progress and completion feedback. Saving does not activate a connection; a completed check asks users to review its individual facts. A compatible activation with a verified identity opens the shared exact-Scope picker. Lookup and selection retain their individual operation restrictions. Select the intended Server-returned Scope, using its complete ID to distinguish duplicate titles; the ID also supplies the button's accessible description. The activation guide then opens Memory and focuses its page heading. Closing the guide restores the activation button without choosing a Scope.

Opening the global Scope picker elsewhere keeps the current page after selection and restores focus to its selector. Cancelling draft confirmation preserves the current input. Confirming a successful Scope switch discards the old Memory or connection-editor draft. Native states rejected as stale cannot open the activation guide or finish Scope navigation. Empty results offer another title, an access request or another connection; loading, permission, authentication and compatibility failures remain separate.

Reopening Desktop loads saved profiles without activating a private session. Local setup offers separately approved installation and service plans, followed by a native handoff into the public default Scope.

## Local Server setup and management

Overview remains the initial page. Its **Get started with PowerContext** guide offers **View local setup** and **Add connection**. Local setup opens and focuses the same **Settings & diagnostics → Local Server** management page; opening it only inspects local facts and retained operation references. Adding a connection opens the existing editor. A saved-profile selector opens the exact selected profile for review, checking and explicit activation; reopening never restores a private connection or Scope.

After activation, the guide opens the shared exact-Scope picker and continues to Memories only after an explicit successful selection. With a selected Scope, it displays the actual connection and full `scope_id`, opens the existing save/search/exact-read/copy workspace, and explains unavailable operations. The three steps describe the journey; they do not track first-memory completion, usage counts or a complete inventory. **Dismiss guide** collapses the tutorial while preserving next actions and recovery; **Revisit guide** restores it. This preference lasts only until Desktop closes. Keyboard focus, existing draft-discard guards, English/Chinese and theme settings apply to these entries.

In disconnected Memories, **Set up locally** opens and focuses **Settings & diagnostics → Local Server**; **Connect an existing Server** opens the existing connection editor. Selecting either path does not install software, activate a connection, run diagnostics or probe readiness.

With distributor-provisioned trusted Installer/Ops resources, choose install, repair, start, stop, restart, login startup or service-registration removal. Review the actual program/configuration/data locations, endpoint, pinned Server version, space requirement and service effects, then explicitly approve the one-shot plan. Installation phases, configuration, registration, process state, liveness and readiness are shown separately. Missing resources leave local controls unavailable and preserve existing-Server access.

Operations retain native references across Desktop exit. Reopening queries the selected operation's authoritative Ops status without replay. An interrupted/failed attempt can offer a fresh approved recovery plan for the original action/options. An unknown live executor is query-only; cancellation is a request, not confirmation of rollback or completion. Records from older bridges remain queryable, but missing action metadata cannot authorize resume.

After setup, explicitly choose **Connect and open default Scope**. Native code rechecks actual ownership, service/configuration/resource facts and the returned endpoint. A pinned managed catalog must name a bundled, current-contract Desktop qualification in `qualification_ref`; unqualified candidate references are rejected. The actual discovery package version must match the resource version. The ordinary connection manager then verifies identity/compatibility and resolves the public default Scope before opening Memory. This action discloses its readiness probe; application reopen never activates a session automatically.

Registration removal preserves configuration and data and does not uninstall Desktop. The OS-managed Server survives Desktop exit. Unfinished installation is not promised to continue after Quit; query its durable result on reopen. Signed Windows/macOS packages, published qualified resources and clean-machine installed acceptance remain release responsibilities under #2108/#2109/#2112.

See [the local setup contract](../docs/en/development/desktop-local-server.md) and [independent Server installation](../docs/en/docs/get-started/install-and-run.md).

## Run the installed preview

Download and extract `desktop-windows-internal-unsigned` from a successful **Desktop validation** Actions run on this branch. The installer is under `src-tauri/target/release/bundle/nsis/`. Its accompanying `.artifacts/windows-smoke.json` records the commit, SHA-256 and signature status; compare the downloaded installer with `Get-FileHash -Algorithm SHA256 <installer-path>`. The current package is unsigned and intended for internal validation.

Install it, then open **PowerContext Desktop Preview** from the Windows Start menu. Vite, Python and a local Server are not prerequisites for launching the installed UI. No connection is active at startup; explicitly connect to an existing Server and select a Scope before saving or searching. Without a Server, the shell and settings remain available. Use the commands below for development mode.

Uninstall Desktop through Windows **Installed apps**. Uninstallation does not manage the independent Server, business database or Agent configuration; removing Server data is not part of removing Desktop.

Repeated launches activate the existing window for this channel. Profile storage is exclusively owned until the application exits, preventing concurrent instances from overwriting saved connections. Late save completions cannot clear the unsaved-input warning of a new editor or Scope.

## Build on Windows

Use Windows 11 x64, Visual Studio C++ Build Tools with a Windows SDK, Node **24.14.1**, pnpm **11.13.1**, Rust **1.95.0 MSVC**, **JDK 11 or newer with `java` available on `PATH`**, and WebView2. `desktop/.mise.toml`, `rust-toolchain.toml`, `pnpm-lock.yaml` and `src-tauri/Cargo.lock` pin the tools and dependencies independently of Python and the website.

The OpenAPI Generator used by `generate` and `generate:check` runs on Java. Its version is pinned in
`openapitools.json` and its SHA-256 in `openapi-generator-checksum.json`; update both when upgrading the generator.
Preparation verifies the cached JAR, or downloads it with `curl` and bounded retries for transient failures such as HTTP
429. A download is used only after its checksum matches. Network access is needed when no verified JAR is available.
Desktop CI restores a separate JAR cache and saves verified downloads before lint, tests, and build, so a later failure
does not discard the download. This applies to Windows, macOS, and Linux jobs.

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

1. Open Connections and add a named profile. HTTP is restricted to literal loopback hosts; other addresses require HTTPS. A reverse-proxy path prefix is preserved.
2. Explicitly choose unauthenticated loopback access or Bearer authentication. Bearer storage uses Windows Credential Manager, macOS Keychain, or Linux Secret Service (GNOME Keyring/KWallet); session-only storage is also available only when explicitly selected. If the native credential store is unavailable or locked, saving fails without writing the secret to profile JSON; choose session-only storage or cancel. Trust/address changes require credential reconfiguration. An optional CA augments system trust without disabling certificate checks.
3. Select a qualified compatibility profile after comparing its tested build with your deployment. The selection does not prove the remote binary identity. See [validation guide](VALIDATION.md) for the exact fixture and supported combinations.
4. Save, then explicitly use the connection. Merely selecting a saved profile does not activate it. Review liveness, readiness, identity and capabilities separately; none implies resource authorization.
5. Open the Scope dropdown and find an authorized Scope by title (50 per page). Selecting a result updates the active Scope and closes the dialog. Selection never creates a Scope or changes Agent bindings. Editing a query cancels its old read; connection and identity changes invalidate old results.

Profiles persist under the app data directory; credentials never appear in profile JSON. Active authorization, session-only credentials, Scope selection and query/results are not restored as an authenticated offline session. Remove a profile to remove its Desktop configuration and owned credential reference; it does not stop the Server or remove business data.

## Save, find and read a note

After explicitly activating a qualified connection and choosing a Scope, use Home's note form or **My memories → Add note**. The target connection and exact Scope are shown before submission. Enter inserts a newline; only the save button submits. The input is plain text, limited conservatively to 8192 raw UTF-8 bytes without truncation. The Server owns normalization and the returned text is authoritative.

Search uses FTS in the selected Scope and returns at most 10 matches. This is not a full directory or history, and ten matches do not establish a total count. **Read exact version** reads the returned Atomic Memory reference (`{family: "atomic-memory", artifact_id, revision}`) at that exact revision; it never substitutes the latest version. Copy buttons explicitly copy either the full plain text or the reference JSON.

A successful save that returns no memory record is reported as an operation success without inventing a reference. A timeout or interrupted dispatched write is **unknown**, not a safe invitation to retry: inspect the original Server/Scope before deciding whether to submit again. Identical text alone cannot identify that operation. Desktop does not automatically replay writes or keep an offline queue. Switching context hides old results while retaining minimal original-operation metadata for this session. See [validation guide](VALIDATION.md) for tested behavior and qualification gaps.

## Explicit readiness and connection identity

Saving, checking, activating, refreshing and ordinary Scope/Memory operations do not probe model or dependency readiness.
After checking a saved profile, **Probe readiness** explains and performs the optional diagnostic explicitly. Its timestamp
is separate from the connection check. A failed probe does not grant or revoke business permissions, activate a profile,
change the Scope, or discard input. While a probe is pending, independently authorized Scope and Memory operations remain
available, including after leaving Connections. Its diagnostic error stays associated with the probed profile revision.
Opening a page and reopening Desktop do not run this action.

The public `get_connection_identity` operation reports the actual deployment, request Principal, authentication state
and Access mode without readiness probes or `server.observe`. Anonymous loopback profiles require matching qualification
for that operation and explicit disabled authentication/Access with no Principal. A generic 503, selected no-token profile,
or previous readiness result cannot establish anonymous identity. Older Servers without this qualified operation require
an upgrade for anonymous use; independently qualified authenticated legacy profiles retain Principal revalidation.
Identity/authentication failures do not fall back. Changes to deployment, Principal, authentication or Access mode invalidate
the active context. Denied capability observations remain independent of qualified, individually authorized Memory operations.

## Current-Scope inventory and usage

In **Observation → Current-Scope inventory & usage**, explicitly activate a qualified connection, select an exact Scope,
choose **Today**, **Last 7 days** or **Last 30 days**, then press **Load statistics**.
The view displays the Server timestamp, Scope coverage, inventory snapshot,
recorded UTC model usage and recall token estimates. Missing token counts remain
**Unknown**; estimates are not billing savings or quality scores. Every chart has
an equivalent table and keyboard-scrollable region. A statistics error does not
disable independent Memory actions. See the [developer contract](../docs/en/development/desktop-statistics.md)
and [qualification evidence](VALIDATION.md#current-scope-statistics-qualification).

For Server source `7d89a97a`, select `sqlite-identity-stats-7d89a97a-v1` to qualify identity,
Memory and statistics together against the same pinned wheel. See the
[combined evidence](VALIDATION.md#server-7d89a97a-identity-runtime-and-statistics-qualification).

## Native discovery results

Connection checks call the public `get_server_info` operation through the existing native transport. `CheckReport.discovery` reports `supported`, `missing`, `denied`, `unavailable`, `invalid`, or `incompatible`, the observed Server metadata, safe errors, and per-operation `qualified`/`unsupported`/`unverified` results with reasons. Compatible discovery minor versions accept additional optional fields in the response and its nested version/feature objects.

Qualification requires an explicitly selected native record matching the bundled contract, or separate authenticated-client evidence for that exact Desktop contract. The latter requires Bearer mode and a valid Principal and preserves the record's original operation set. A discovery 404 permits that record's independently qualified legacy operations; 401, 403, 503, malformed responses and incompatible products/required majors do not select a legacy fallback. Missing feature groups, unsupported feature versions and absent operation IDs restrict the affected operations. Exact Artifact reads require their own qualification; the `memory.explicit` group does not establish that support. Discovery metadata never grants authorization or attests a remote binary.

Current profiles require `get_connection_identity`; a missing advertised identity operation cannot downgrade them to legacy Principal checks. A qualified observation-only 403 preserves independently authorized operations once that identity succeeds. Scope listing/default lookup/selection, Memory operations and statistics revalidate deployment, Principal, authentication and Access mode through that identity endpoint before dispatch and before returning private results. Changed or failed identity clears the active context, invalidating Scope selections, cursors and pending reads. Legacy profiles retain their discovery and Principal fences. Reconnect explicitly to establish a new context. Package version changes alone do not change deployment identity.

Submitted writes retain their original endpoint, `serverId` (null for qualified legacy Servers), Principal, Scope and generation. If the post-write identity check fails, a successful HTTP reply is treated as an unknown outcome: private bodies/references are withheld and the write is never automatically replayed. The original deployment is shown in write recovery feedback. The submitted input survives that disconnection as a read-only recovery draft in the current window, with explicit copy/discard actions; it is never inserted into a new target's form or persisted. Closing the window loses it. Confirmed navigation discards it, and a late response cannot restore an explicitly discarded draft. A late write cannot invalidate a newly activated context. Qualified legacy sessions require discovery to remain 404; discovery appearing requires explicit rechecking rather than silently acquiring a deployment identity. A failed connection recheck removes the previous cached report instead of leaving old verification visible.

Desktop retains each submitted input in application memory from the start of the native call, independently of the form. An automatic disconnection during a concurrent read therefore leaves a read-only copy even while the write is pending. Recovery distinguishes pending, unknown, rejected and attempts without a receipt. A retry does not discard earlier uncertain input, including when that retry fails before its mutation reaches the Server. Each attempt has its own local identity: only a successful receipt clears its input, rejected saves keep their text for explicit recovery, and explicit discard removes only the selected copy (or all copies when confirming navigation). Late receipts cannot restore discarded inputs or clear another attempt. Inputs are limited to 8192 UTF-8 bytes per attempt; copies remain for pending, uncertain or rejected attempts until success, explicit discard or window close. They contain user input and observed original-target metadata, not returned private Server bodies, and are never replayed or persisted.

These checks observe identity around requests; the public mutation contract has no conditional Server-identity precondition. They cannot atomically prevent an endpoint from changing between identity verification and dispatch, or detect a replacement that changes back between observations. Legacy Servers have no durable deployment fence. Discovery does not attest binary identity. Connection checks and ordinary identity revalidation do not probe readiness; the separate diagnostic action is explicit.

Connections displays discovery separately from the compatibility verdict, including qualified observation denial and the reason for an incompatible product or major version. Other failed discovery checks keep business operations unavailable without removing the selected qualification record. Correct the connection or service and explicitly recheck. Only a discovery 404 permits the qualified legacy policy described above. A pending readiness probe does not block checking or activating another connection; switching context invalidates the old diagnostic result without promising to stop work already running on the Server.

Save, search, exact revision reads, Scope lookup and Scope selection each require their own entry in `supportedOperations`; the aggregate compatibility verdict does not enable other operations. An unavailable action explains missing features, unsupported feature versions, missing operation support or missing independent qualification. Independently supported actions remain usable, and Overview shows availability for each Memory feature. Native request-time authorization and compatibility checks remain authoritative.

## Contracts and resources

`pnpm --dir desktop generate` derives TypeScript schemas, the reviewed thirteen-operation manifest, and the Rust wire models from `openapi/powercontext.yaml`; `generate:check` detects drift, including a normalized contract SHA-256. The OpenAPI Generator CLI version is pinned in `desktop/openapitools.json`, and the limited Rust customization lives in `desktop/scripts/openapi-generator/rust/`. Generated `src-tauri/src/transport/wire.rs` must not be edited by hand: after changing the contract or generator template, run `pnpm --dir desktop generate`, then run `pnpm --dir desktop generate:check` in CI. Typed Rust adapters consume that generated manifest and generated wire schemas. No public route is independently handwritten in the application. The manifest is not an IPC permission grant.

`cargo run --locked --manifest-path desktop/src-tauri/Cargo.toml --example export_ipc` derives the TypeScript IPC request/receipt/error types from Rust. `ipc:check` verifies them. IPC exposes typed connection, Scope, memory and diagnostic operations to the main window only; no generic fetch, shell, file, database or secret-read command is granted.

The canonical brand source is `website/assets/powercontext-color.png`, which is read directly without running the website. `pnpm --dir desktop icons` extracts its square mark and uses the pinned Tauri CLI to derive the Windows icon; `icons:check` verifies all three generated assets against the canonical source. UI SVGs originate from the repository's Desktop design assets and are promoted into `ui/src/assets/` for reproducible builds. They are project resources under the repository Apache-2.0 license.

## Native credential feasibility

```powershell
cargo run --locked --manifest-path desktop/src-tauri/Cargo.toml --example credential_probe
```

This explicit probe creates a uniquely named synthetic credential in the preview namespace, loads it in another process and deletes it. It never reads another application's credential or prints a secret. Normal tests simulate unavailable storage and require an explicit session-only choice; a native-store failure never downgrades a persistent request or writes the secret to profile JSON. Do not treat the probe as end-to-end S2 credential-form verification.

The Windows CI workflow runs on PRs and the preview branch, verifies native vault persistence, builds an unsigned internal installer, and tests Chinese-path installation/uninstallation on its disposable runner. It uploads the installer and a JSON smoke report. CI and mocked IPC tests do not prove clean-machine installation, notification activation, independent service login or Agent capture/recall.

## Local service status

On Linux, the Local Server settings page can inspect the PowerContext user service through the trusted Ops Bridge. This check is read-only: it reports supported, registration, ownership, manager, liveness, readiness and maintenance status, while keeping paths, commands, environment values and raw process output out of the UI.

The bridge only addresses PowerContext's registered service target and rejects untrusted windows, remote origins and arbitrary renderer input. A missing or unavailable local service does not disable remote Server connections. The page uses `ops.inspect` for read-only status inspection; with a valid Linux binding, explicitly approved plans dispatched through `ops.apply` can install, repair, start, stop or restart the personal service. These lifecycle operations retain the same ownership and approval rules.

The unit is written to the current user's `$XDG_CONFIG_HOME/systemd/user/` directory, or `~/.config/systemd/user/` when `XDG_CONFIG_HOME` is unset, and all manager calls use `systemctl --user`. Normal installation and recovery do not require `sudo`, never write a system unit under `/etc/systemd/system/`, and never call `loginctl enable-linger`. At login, the user's existing systemd manager may activate the enabled unit through `default.target`; at logout, the service follows that user manager's normal lifetime. If the account already has linger enabled by the user or administrator, PowerContext does not change that setting or silently create system-wide persistence.

Linux validation combines the Desktop Rust IPC/Ops Bridge tests with the real systemd `--user` lifecycle suite in the [native personal service workflow](../.github/workflows/native-service.yml). The lifecycle suite covers installation, restart, uninstall, foreign registrations, unrelated user services, recovery after an external stop, an unavailable user manager, and the user-session boundary. It verifies that login activation is the user's `default.target`, explicit stop leaves that activation enabled, the pre-existing linger state is unchanged, and no system unit is created. The suite does not force a logout of the CI account; actual GNOME session logout/login qualification belongs to the Ubuntu Desktop package acceptance. The managed-resource candidate workflow also generates a real Linux Ops bundle from a pinned standalone Python runtime and runs it through the native manifest/digest trust boundary; that candidate check does not claim signed release qualification.

## Linux Debian package boundary

The optional Ubuntu 24.04 Linux build uses `src-tauri/tauri.linux.conf.json` to produce the normal `PowerContext Desktop` identity as an `amd64` Debian package. Its package contract declares the WebKitGTK, GTK, Ayatana AppIndicator and librsvg runtime libraries, and the Linux Desktop workflow verifies the Debian control metadata, executable, desktop entry, icon, package version and SHA-256 evidence before uploading the artifact. This is the 08-C build/artifact check; it does not claim that the package has passed the installed GNOME Wayland/X11, upgrade/removal or accessibility qualification required by 08-D.

## Installed Ubuntu package qualification

08-D must be run by the named Linux owner in a real Ubuntu 24.04 GNOME session, once as Wayland and once as X11. The harness refuses a headless runner, a non-GNOME desktop, or a mismatched session type. From the repository root, first authorize the package-management commands in an interactive terminal with `sudo -v`, then run:

```sh
uv run --locked python desktop/tests/linux_installed_acceptance.py \
  --package 'desktop/src-tauri/target/release/bundle/deb/PowerContext Desktop_0.1.0_amd64.deb' \
  --session-type wayland \
  --version 0.1.0 \
  --output .artifacts/linux-installed-wayland.json
```

Repeat the command from an actual GNOME X11 login with `--session-type x11` and a separate evidence path. The harness installs the real package with `apt-get`, launches `/usr/bin/powercontext-desktop` under the current user session, verifies that no system unit is installed, removes the package, and checks that user profile data and independent Server data survive. A run without `--previous-package` is explicitly partial; complete 08-D upgrade evidence must provide the exact older Debian package with `--previous-package` and produce `installed_package_qualification_passed`. Record the package SHA-256, owner, session, GNOME/WebView versions and both evidence files in the validation report. This procedure does not claim signed-release or accessibility qualification unless those checks are separately recorded.

After the package boundary passes, exercise the installed UI in the same real session. The UI harness uses a disposable Server wheel and compatibility record, so build a disposable fixture package rather than reusing the normal 08-C package artifact:

```sh
uv sync --locked --python 3.12
uv build --wheel --out-dir desktop/.artifacts/server-wheel
uv run --no-sync python desktop/tests/fixture_qualification.py --server-commit "$(git rev-parse HEAD)"
(cd desktop && pnpm tauri build --bundles deb --ci --features ci-fixtures \
  --config src-tauri/tauri.linux.conf.json -- --locked)
```

The `ci-fixtures` feature is for this disposable acceptance package only; it must not be used for a release artifact. Install the native WebDriver tools once, authorize package management with `sudo -v`, and run:

```sh
cargo install tauri-driver --locked
sudo apt-get install --no-install-recommends webkit2gtk-driver wl-clipboard xclip xsel
sudo -v
uv run --locked python desktop/tests/installed_linux_ui.py \
  --package 'desktop/src-tauri/target/release/bundle/deb/PowerContext Desktop_0.1.0_amd64.deb' \
  --session-type wayland \
  --version 0.1.0 \
  --output .artifacts/linux-installed-ui-wayland.json
```

Repeat from a real GNOME X11 login with `--session-type x11`. This drives the installed Tauri package through `tauri-driver` and WebKitWebDriver and runs the shared connection-to-Scope journey, save, bounded search, exact read, clipboard paste-back and session-observation/reset flows. The report records package and driver hashes, the packaged origin, session identity, workflow results, logs and a screenshot. It refuses headless/browser-only execution. IME, keyboard/focus, screen reader, high contrast and small-window/scaling checks remain manual 08-D checklist items and must be recorded separately.

## Local CLI diagnostics

Settings provides explicit local service and Agent integration checks. They remain separate from the active remote connection; a missing local CLI does not disable remote operations. Integration checks may start temporary Agent helpers and do not prove capture/recall.

Register an explicitly trusted local installation in `%APPDATA%/com.powercontext.desktop.preview/diagnostic-cli.json`:

```json
{
  "executable": "C:/trusted/powercontext/Scripts/powercontext.exe",
  "sha256": "REPLACE_WITH_VERIFIED_64_CHARACTER_SHA256",
  "source": "explicit_local_installation"
}
```

On Linux, put the same file at `$XDG_DATA_HOME/com.powercontext.desktop.preview/diagnostic-cli.json`; when `XDG_DATA_HOME` is unset, this resolves to `~/.local/share/com.powercontext.desktop.preview/diagnostic-cli.json`. The registered executable must be the absolute path to the `powercontext` file (not `powercontext.exe`), and the `sha256` value must be the verified 64-character digest. The `source` must be `explicit_local_installation`.

The native adapter verifies the absolute executable path and pinned digest before running either `service status --json` or `doctor codex claude-code dsh openclaw opencode pi hermes workbuddy kimi-code zcode --json`. Registration does not require a version; legacy `version` fields are ignored. Compatibility is determined by the diagnostic response matching the adapter's supported output schema. The observed CLI version is collected for display after a valid diagnostic response; an unavailable version is shown as unknown and does not reject the response. This is a local installation pin, not publisher-signature verification; the Python environment and dependencies must also be trusted. Update the registered digest if the executable changes. No PATH-first CLI selection or renderer-provided commands are accepted.

The optional version query has a 15-second deadline, service status 20 seconds, and integration diagnostics 60 seconds. Each invocation limits combined stdout/stderr to 256 KiB. Windows helpers run hidden in an owned Windows Job; Linux and macOS helpers run in a private POSIX process group. Completion, timeout and cancellation clean up the helper and its descendants without affecting unrelated processes. Only allowlisted status fields reach the UI. Valid unhealthy JSON remains useful even with exit code 1. Isolated real-CLI checks pass; installed-application qualification remains open in [validation guide](VALIDATION.md).

[Validation guide](VALIDATION.md) describes reproducible checks and outstanding platform and product gates.

## Remote installed-package acceptance

Windows GitHub Actions builds an unsigned installer, installs into a temporary Chinese path, and uses a matching Microsoft-signed WebDriver to operate the actual installed WebView2 page. An independent SQLite Server with synthetic data supports explicit connection activation, exact Scope selection, multiline Chinese note save, FTS search, exact reading, and paste-back verification of copied text and reference. The fixture Server and its temporary workspace are cleaned up afterward.

Reports, a screenshot and driver logs accompany the installer in the `desktop-windows-internal-unsigned` artifact. Failed or pending steps are not acceptance passes. The UI script permits only GitHub Windows runners and does not operate your local desktop. Hosted runners do not establish clean standard-user Windows 11, actual IME, screen-reader or Agent-host qualification.

To diagnose installed UI tests, manually dispatch `Desktop validation` with `installer_run` set to an existing Desktop CI run ID. It verifies the original package commit, digest and size before reusing that exact installer, and reports harness and installer commits separately. This diagnostic run does not replace final full-build acceptance.

Installed UI acceptance also checks content isolation between two independent connections, disconnect/reconnect, Server data preservation after removing an inactive profile, and the unknown outcome without replay after a real committed write loses its response. Credit each scenario only when its matching run report passes.

The CI-only lifecycle scenario forcibly ends its own installed Desktop process after saving a synthetic note, then checks that the independent Server still serves the original exact entry and accepts a new readable write. Consult the matching lifecycle report for its result; it does not simulate normal window closure or uninstall preservation.

Installed boundary checks exercise an 8192-byte Unicode note, reject over-budget input, display zero and capped-ten search results, and verify cancel/confirm behavior when disconnecting with an unsaved draft. Each result requires its matching remote report.

After upgrading from an earlier preview, open Connections and select your saved connection. Profiles matching the bundled API contract, or separately qualified for this authenticated client, appear under “Available for this Desktop build”; compare their tested Server builds with your deployment before selecting one, saving, checking and explicitly using the connection again. New connections start with no compatibility selection.

Historical profiles remain disabled unless separate current-client evidence qualifies their recorded operations for the selected authentication mode. `sqlite-atomic-112db11e-v1` and `sqlite-atomic-3cefa45a-v1` remain available in Bearer mode under that evidence, preserving saved selections and Principal revalidation; anonymous use still requires an upgrade. A saved incompatible selection remains visible until explicitly replaced; it is never silently upgraded. For Server source `7d89a97a`, choose `sqlite-identity-stats-7d89a97a-v1`, whose recorded source, wheel and contract must match the actual deployment, then check and explicitly activate the connection. Other source-specific records retain their identities and evidence. The separate `ci-fixtures` qualification is only for disposable tests. See the [validation guide](VALIDATION.md#server-7d89a97a-identity-runtime-and-statistics-qualification) for the qualified operation set and platform limits.

## Build on macOS

Use macOS 12 or later, Xcode Command Line Tools (`xcode-select --install`), Node **24.14.1**,
pnpm **11.13.1**, Rust **1.95.0**, and **JDK 11 or newer with `java` available on `PATH`**.
Build on the target architecture (Apple Silicon or Intel).

`generate:check`, included in `lint` and `build`, runs the Java OpenAPI Generator. The first run
may download its pinned JAR from Maven Central using `curl`; later runs verify and reuse it as described above.

```sh
cd desktop
pnpm install --frozen-lockfile
pnpm desktop:dev
# Or build the app bundle and disk image:
pnpm desktop:build
```

The app is in `src-tauri/target/release/bundle/macos/`; the installer is in
`src-tauri/target/release/bundle/dmg/`. Open the DMG and drag the app to Applications.
Launch **PowerContext Desktop Preview**. An independent Server is required for memory operations.
Persistent Bearer credentials use macOS Keychain; session-only storage remains an explicit option.
Removing the app does not remove Server data or Keychain credentials. Remove saved connection profiles
in the app first if their credentials must also be deleted.

Builds are unsigned internal previews. Developer ID signing, notarization, clean-machine Gatekeeper,
accessibility, actual IME input and installed-app Keychain prompts require separate qualification.
The macOS CI jobs test Apple Silicon and Intel builds; their existence is not evidence of a passed run.

macOS local diagnostics read `diagnostic-cli.json` under
`~/Library/Application Support/com.powercontext.desktop.preview/`. Register an absolute executable
named `powercontext`, its SHA-256 digest, and `source: "explicit_local_installation"`, using the same
JSON contract as Windows. A renderer cannot supply the executable or arguments. The native adapter
executes a private read-only copy of the verified launcher. Use a self-contained executable or a
launcher with an absolute interpreter path; launchers that locate dependencies relative to themselves
are unsuitable. The CLI must not depend on a shell profile or an interactive terminal.
Diagnostics keep the existing output limits and deadlines and terminate their private process group
on completion, timeout and cancellation. Before normal application exit, Desktop rejects new diagnostics,
cancels active work and waits for process-group cleanup and launcher reaping. Read-only diagnostics do not manage LaunchAgents; explicit Local Server actions use trusted independent Ops.

A pending local connection handoff may update the observed connection state after navigation. It opens Memories only while the initiating UI intent remains current; later navigation or editing keeps the current page, input and discard guard intact.
