---
title: Desktop product resources
description: Prepare pinned, redistributable Ops resources and a durable Server download catalog for a product build.
---

# Desktop product resources

The [candidate workflow](desktop-candidate-assembly.md) produces unqualified build artifacts. Product packaging additionally needs an embedded independent Ops runtime and a Server catalog pointing at approved durable downloads. `scripts/prepare_desktop_product.py` prepares these inputs without publishing assets, installing a Server, or claiming platform acceptance.

## Prepare the exact inputs

Use the native target's complete [resource producer output](managed-resource-production.md), including `candidate.json`, `server/catalog.json`, `server/server.tar.gz`, and the expanded `ops/` tree. Windows also needs the producer's `ops.tar.gz`. This is the producer's output directory, not the renamed aggregate Desktop artifact. Preserve its provenance and obtain the SHA-256 of `candidate.json` from the trusted producer run. A checksum found beside an untrusted download is not an independent trust source.

Choose a non-`ci-` qualification reference for the qualified Server build (not starting with `unqualified-candidate:`). The Server commit, actual wheel digest, and HTTP contract digest must match these resources and the Desktop checkout. Qualify that exact Server build through [#2101](https://github.com/oceanbase/powercontext/issues/2101) before preparing a product; do not use a fixture identifier or relabel an unqualified candidate.

Publish the exact Server archive to an approved immutable HTTPS asset URL before distributed clients use it. Allowlist the initial origin and any approved redirect origins. Temporary signed query URLs, placeholder hosts, Actions artifact downloads, and mutable `latest` routes are unsuitable. The script rejects query URLs and reserved placeholder hosts; release owners still approve the URL's immutability, origin policy, retention, and actual availability. It makes no network request. Ops retains the existing archive size/hash/inventory checks and interrupted-download recovery.

On each native build host, from the repository root:

```sh
uv run --locked --no-dev --group resource-build python scripts/prepare_desktop_product.py \
  --resources /absolute/producer-output \
  --candidate-sha256 <trusted-producer-candidate-sha256> \
  --output /absolute/product-resources \
  --version <desktop-X.Y.Z> \
  --server-url <approved-immutable-server-archive-https-url> \
  --allowed-origin <approved-https-origin> \
  --qualification <server-qualification-ref>
```

Repeat `--allowed-origin` for redirects. Use a fresh output directory each time. The script verifies producer bindings, actual Server archive bytes, the complete Ops tree and executable, target identity, and the exact product qualification. It copies the helper, updates the catalog URL and qualification reference, pins the resulting catalog and Ops manifest, and atomically publishes the staging directory only after verification. Inputs remain unchanged. It emits:

- `server/catalog.json` and `ops-provision.json` for the application resource directory, alongside `ops.tar.gz` on Windows or `ops/` on macOS.
- `tauri.product.conf.json`, with product identity `com.powercontext.desktop`, the selected Desktop version, and platform-specific Ops packaging. Keep the staging directory at its original absolute location through the build.
- `product-resources.json`, which records producer/resource bindings and the selected qualification. Signing and installed acceptance are explicitly `not_performed`; this is not a publication manifest.

From `desktop/`, build without preview features:

```sh
pnpm install --frozen-lockfile
pnpm tauri build --config /absolute/product-resources/tauri.product.conf.json --ci --no-sign -- --locked
```

Tauri automatically applies the checked-in macOS platform configuration. Windows uses the checked-in current-user NSIS configuration. Do not also merge `tauri.ops.conf.json`, which stages only pins for the legacy externally provisioned helper. An unsigned build checks assembly; it does not establish clean-machine installation, service lifecycle, or release qualification. Signing nested code changes hashes: regenerate producer inventories and bindings, stage final resources again, then sign the outer application. [#2108](https://github.com/oceanbase/powercontext/issues/2108) and [#2109](https://github.com/oceanbase/powercontext/issues/2109) own platform acceptance and signing; [#2112](https://github.com/oceanbase/powercontext/issues/2112) owns publication of final tested bytes.

## Runtime deployment and recovery

On supported macOS and Linux builds, the bundled Ops helper must accept protocol v2 `agent_discover` with `--host-only` and protocol v1 for Server operations. Read-only Agent discovery verifies the full packaged `ops/` tree against the pin on every launch and runs it in place with `-I -S -B` and a private working directory. It needs neither a Server binding nor a deployed copy. Verification and execution share a five-second deadline. Missing or untrusted Ops disables Agent management. An execution failure never selects another interpreter.

On Windows, NSIS deploys the pinned Ops archive into `%LOCALAPPDATA%\PowerContext\Ops\bundles\<manifest-sha256>` before setup completes. Deployment verifies the archive and the extracted tree, publishes the helper atomically, and removes the installer payload. Desktop checks and runs that installed copy. If it is missing or damaged, rerun the trusted installer to repair it.

For Server operations on macOS, Desktop verifies the packaged `ops/` tree and deploys it to `PowerContext/Ops/bundles/<manifest-sha256>` under the current user's local data directory on first use. Later launches verify the packaged source and the matching deployed tree. Builds configured for external provisioning use the fixed `PowerContext/Ops/bundle` directory.

Both deployments use a private temporary directory and a cross-process lock. A damaged copy moves to `damaged-<uuid>` after its replacement passes verification. Desktop removal preserves independent helper copies, Ops references and journals, Server registration, and user data. Server installation and service changes still require the Desktop plan and approval flow.
