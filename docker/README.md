# PowerContext Server and Gateway containers

Build the image from the root of a Git checkout:

```bash
if POWERCONTEXT_VERSION=$(uvx --from hatchling --with hatch-vcs hatchling version) && [ -n "$POWERCONTEXT_VERSION" ]; then
  docker build \
    --file docker/Dockerfile \
    --build-arg "POWERCONTEXT_VERSION=${POWERCONTEXT_VERSION}" \
    --tag powercontext-server:local \
    .
else
  printf '%s\n' 'Could not resolve the PowerContext version. Check the Git checkout or use the source archive instructions.' >&2
  false
fi
```

### Build from a source archive

A source archive has no `.git` metadata. Check out the exact revision and record its package version with the
Hatchling command above. These commands export that same revision to a new temporary directory and print the
extracted source path.

```bash
archive_dir=$(mktemp -d) &&
  git archive --format=tar --output="$archive_dir/powercontext.tar" HEAD &&
  mkdir "$archive_dir/source" &&
  tar -xf "$archive_dir/powercontext.tar" -C "$archive_dir/source" &&
  printf '%s\n' "$archive_dir/source"
```

Enter the printed source directory, export the recorded version as `POWERCONTEXT_VERSION`, and build the image.

```bash
if [ -n "${POWERCONTEXT_VERSION:-}" ]; then
  docker build \
    --file docker/Dockerfile \
    --build-arg "POWERCONTEXT_VERSION=${POWERCONTEXT_VERSION}" \
    --tag powercontext-server:local \
    .
else
  printf '%s\n' 'Set POWERCONTEXT_VERSION to the package version recorded before export.' >&2
  false
fi
```

### Run the image

The image includes `pylibseekdb==1.4.0.post2` and defaults to embedded seekdb. The dependency is pinned to this exact
version, so rebuilding the image does not automatically pick up a newer seekdb release. Run the Server with persistent
database and scheduler data:

```bash
docker run --rm \
  --name powercontext-server \
  --publish 127.0.0.1:8000:8000 \
  --volume powercontext-data:/data \
  powercontext-server:local
```

The image listens on `0.0.0.0:8000` inside the container. Keep the host-side publish address on loopback unless bearer
authentication and a TLS-terminating network boundary are configured. See
[`Deploy the Server`](../docs/en/docs/operate/deploy-server.md) for the remote-access setup.

The image stores its default data under `/data` and exposes a Docker health check backed
by `GET /health/ready`. Runtime or database failures return `not_ready` with HTTP 503. A configured inference failure
returns `degraded` with HTTP 200, so database-backed operations remain in traffic while the response exposes the
affected capability. Provider checks make one minimal real request at startup. `ready` and `misconfigured` results
are cached for 300 seconds; `timeout` and `unavailable` results are retried after 30 seconds, and concurrent health
requests share one refresh. Checks use the Runtime's credentials and never expose them in the response. Configure
another database or inference provider with the same `POWERCONTEXT_SERVER_*` environment variables used by a regular
Server installation.

With the image's default `POWERCONTEXT_HOME=/data`, embedded seekdb stores its data in `/data/seekdb`. Mount `/data`
as a persistent volume so both the database and scheduler state survive container replacement. A regular Python
installation still defaults to SQLite; the seekdb default applies to this image.

### Use a bind mount or a fixed mount path

The image runs as UID/GID `10001:10001`. Docker initializes a fresh named volume at `/data` from the image's
directory. A bind mount exposes an existing host directory with its own permissions. On a Linux host, prepare a
dedicated directory for the container user. On platforms with user namespace remapping, grant access to the
corresponding mapped IDs.

```bash
sudo install -d -m 0750 -o 10001 -g 10001 /srv/powercontext-state
docker run --rm \
  --name powercontext-server \
  --publish 127.0.0.1:8000:8000 \
  --mount type=bind,source=/srv/powercontext-state,target=/state \
  --env POWERCONTEXT_HOME=/state \
  powercontext-server:local
```

If your platform mounts a persistent volume at a fixed path, set `POWERCONTEXT_HOME` to that writable path.
The default seekdb location is `$POWERCONTEXT_HOME/seekdb`. If you already set
`POWERCONTEXT_SERVER_DATABASE_PATH`, keep it pointed at the existing database through its mounted path.
Moving a mount or changing the database path does not migrate the stored data.

A permission error for `seekdb.pc-migration.lock` points to the parent of the configured seekdb path.
A permission error for `cursor-signing.key.lock` points to the PowerContext state directory. The container
user needs write access to both directories.

### Keep an existing SQLite database

When upgrading a deployment that uses SQLite, explicitly set `POWERCONTEXT_SERVER_DATABASE_KIND=sqlite` and reuse
its data volume and any existing `POWERCONTEXT_SERVER_DATABASE_URL` override:

```bash
docker run --rm \
  --name powercontext-server \
  --publish 127.0.0.1:8000:8000 \
  --volume powercontext-data:/data \
  --env POWERCONTEXT_SERVER_DATABASE_KIND=sqlite \
  powercontext-server:local
```

Without a URL override, this uses `/data/powercontext.db`. Selecting seekdb opens a separate database and does not
migrate existing SQLite records. To use embedded seekdb, remove any `POWERCONTEXT_SERVER_DATABASE_URL` setting;
SQLAlchemy URLs are not valid for this backend. See [database setup](../docs/en/docs/get-started/install-and-run.md)
for other backend settings.

## Network exposure

PowerContext refuses to start an unauthenticated Server on a non-loopback address unless
`POWERCONTEXT_SERVER_ALLOW_UNAUTHENTICATED_NON_LOOPBACK=true` opts in. The image binds `0.0.0.0` so a published
port is reachable, and its network namespace is the controlled boundary that opt-in is meant for, so the image sets
it by default and the `docker run` above starts without extra configuration. Access is still governed by which ports
you publish (`--publish`) and the surrounding network. For an exposed deployment, put the Server behind a
TLS-terminating proxy and enable enforced Access Control with
`POWERCONTEXT_SERVER_ACCESS_MODE=enforced` and `POWERCONTEXT_SERVER_AUTH_TOKEN=...`; in enforced mode the
opt-in is no longer required.

## Gateway image

`docker/gateway.Dockerfile` packages the released `pc-gateway` executable on `gcr.io/distroless/cc-debian12`. It does
not compile Rust, so the image runs the same binary, version string and SHA256 as the Release archive. The image has no
shell or package manager, runs as UID/GID `10001:10001` like the Server image, listens on `0.0.0.0:8787` and requires
`PC_GATEWAY_API_KEY` because the listener is not loopback. It has no Docker health check; probe `GET /healthz` from
outside the container.

Build it from the Linux archives of a published Release. Verification runs the extracted binary, so on a host that is
not Linux on the same architecture, run it inside a Linux container of the target platform:

```bash
version=1.6.5
git fetch https://github.com/oceanbase/powercontext.git tag "powercontext-v${version}"
commit=$(git rev-parse "powercontext-v${version}^{commit}")
gh release download "powercontext-v${version}" --repo oceanbase/powercontext --dir dist/gateway-release \
  --pattern "powercontext-gateway-${version}-*-unknown-linux-gnu.tar.gz*"
rm -rf dist/gateway-image   # verify --extract-to requires a new directory
mkdir -p dist/gateway-image
for pair in amd64:x86_64-unknown-linux-gnu arm64:aarch64-unknown-linux-gnu; do
  arch=${pair%%:*} target=${pair#*:}
  docker run --rm --platform "linux/${arch}" --user "$(id -u):$(id -g)" \
    --volume "$PWD:/src:ro" --volume "$PWD/dist/gateway-image:/out" \
    python:3.11-slim-bookworm python3 -I /src/scripts/gateway_distribution.py verify \
    --version "${version}" --commit "${commit}" --target "${target}" \
    --directory /src/dist/gateway-release --extract-to "/out/${arch}"
done
```

`verify` checks the archive checksum, its manifest and the binary's `--version` identity before extracting into
`dist/gateway-image/<arch>/`. Running the other architecture's container needs QEMU emulation; to build only the host
architecture, keep one entry in the loop and one `--platform` value below. The repository's `.dockerignore` excludes
`dist/`, so the extraction directory, not the repository root, is the build context:

```bash
docker buildx build \
  --file docker/gateway.Dockerfile \
  --platform linux/amd64,linux/arm64 \
  --build-arg "POWERCONTEXT_VERSION=${version}" \
  --build-arg "POWERCONTEXT_SOURCE_REVISION=${commit}" \
  --tag "ghcr.io/oceanbase/powercontext-gateway:${version}" \
  dist/gateway-image
```

The Dockerfile has no `RUN` step, so both platforms build on one machine without emulation. A multi-platform result
must be pushed with `--push` or exported with `--output`; for a single platform, add `--load` to use it locally. Check
the result with `docker run --rm ghcr.io/oceanbase/powercontext-gateway:${version} --version`.

## Run Core and Gateway with Docker Compose

`docker/compose.yaml` runs the Server (Core) and the Gateway as two containers on one host. Core listens only on
`/run/powercontext/core.sock` and publishes no port. The Gateway publishes the single entry point, serves the
`/gateway/*` model routes and forwards every other request, including the API, MCP and Dashboard, to Core over that
socket. Both containers run as `10001:10001` and share the `pc-run` volume, a memory-backed tmpfs owned by that user
with mode `0700`, which satisfies Core's private-directory check. Data stays in the `pc-data` volume.

Run Compose from the `docker/` directory so it reads `docker/.env` and an optional `docker/compose.override.yaml`.
`docker/.gitignore` keeps the override file and the default backup directory out of commits.

> **Build the Gateway image first.** Until a registry publishes `powercontext-gateway`, `docker compose up` cannot pull
> it. Build and tag it locally as described in [Gateway image](#gateway-image) before starting the stack.


```bash
cd docker
cp .env.example .env
# Set PC_GATEWAY_API_KEY and the upstream provider in .env.
docker compose up -d
curl --fail http://127.0.0.1:8787/healthz
curl --fail http://127.0.0.1:8787/v1/server-info
curl http://127.0.0.1:8787/gateway/v1/chat/completions \
  --header 'Authorization: Bearer <PC_GATEWAY_API_KEY>' \
  --header 'X-PowerContext-Scope-ID: <scope_id>' \
  --header 'Content-Type: application/json' \
  --data '{"model":"<model>","messages":[{"role":"user","content":"ping"}]}'
```

Replace the placeholders with the key from `.env`, an existing Scope and the model your client sends. A fresh
database has no Scope, and a model request for a missing Scope returns HTTP 503 `gate_paused`: create one with
`POST /v1/scopes`, then send its `scope_id` in `X-PowerContext-Scope-ID` or set `PC_GATEWAY_DEFAULT_SCOPE` in `.env`.
The model routes also need a Core target for the Gateway profile `default`, set through
`POWERCONTEXT_SERVER_INFERENCE_PROTECTION` in `.env` as shown in `.env.example`. Without one, every model request
returns HTTP 400 `target_unsupported`; see
[Configure a supported target](../docs/en/docs/operate/inference-protection.md#configure-a-supported-target).

The Gateway starts only after Core reports healthy through the socket. The first start initializes embedded seekdb and
can take several minutes; the Core health check allows up to ten minutes, and `docker compose up -d` waits for it.
Later starts with existing data are much faster. `/v1/server-info` through the Gateway returns the Core identity, which
confirms the whole chain.

`.env` only feeds variable substitution. Each service forwards the keys listed in its `environment:` section. A key
listed without a value takes its value from `.env` or from the shell that runs `docker compose`, and stays unset in the
container when neither defines it. Gateway provider keys therefore never reach Core. A key set to an empty value is
passed as an empty string, which the Server treats as a real setting, so give every uncommented key a value.
To pass other settings, add them in `compose.override.yaml`; give `core` and `migrate` the same Core settings so a
migration plan is reviewed against the running configuration:

```yaml
services:
  core:
    environment:
      POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL_SETTINGS: '{"temperature": 0}'
  migrate:
    environment:
      POWERCONTEXT_SERVER_INFERENCE_GENERATION_MODEL_SETTINGS: '{"temperature": 0}'
```

The Gateway publishes `127.0.0.1:8787` by default. It forwards Core requests with the client's own credentials, and the
Gateway key protects only the model routes. Before changing `PC_GATEWAY_BIND` to a non-loopback address, set
`POWERCONTEXT_SERVER_ACCESS_MODE=enforced` and `POWERCONTEXT_SERVER_AUTH_TOKEN`, give the Gateway a Core credential
in `PC_GATEWAY_CORE_TOKEN`, and terminate TLS in front of the port. See
[Gateway authentication boundaries](../docs/en/docs/operate/deploy-server.md#gateway-authentication-boundaries).

The Dashboard is off by default. Behind such a TLS proxy, Core still receives the Dashboard's requests as plain HTTP on
its socket, so its same-origin check rejects the browser's HTTPS `Origin` with 403 and login cannot complete. When the
proxy accepts only HTTPS, enable the Dashboard and declare the external scheme in `compose.override.yaml` for both
`core` and `migrate`. Setting these keys in `.env` alone has no effect, because they are not in the forwarded
`environment:` list:

```yaml
services:
  core:
    environment:
      POWERCONTEXT_SERVER_DASHBOARD_ENABLED: "true"
      POWERCONTEXT_SERVER_HTTP_UDS_EXTERNAL_SCHEME: https
  migrate:
    environment:
      POWERCONTEXT_SERVER_DASHBOARD_ENABLED: "true"
      POWERCONTEXT_SERVER_HTTP_UDS_EXTERNAL_SCHEME: https
```

The scheme applies to every request on the socket, so the HTTPS proxy must be the only external entry to the Gateway
port: keep `PC_GATEWAY_BIND` on loopback with the proxy on the same host, or otherwise make the port reachable only from
the proxy. Over plain HTTP on the published port, Dashboard sign-in and other Origin-checked actions then fail. The
proxy must forward the browser-facing `Host` header, which the Gateway passes to Core unchanged. Leave the scheme
unset for the default plain-HTTP access on `127.0.0.1:8787`. See
[Listen on a Unix domain socket](../docs/en/docs/operate/deploy-server.md#listen-on-a-unix-domain-socket) and
[Enable authentication](../docs/en/docs/operate/deploy-server.md#enable-authentication).

### Choose an image registry

Both images use the `PC_IMAGE_REGISTRY` prefix, so one line in `.env` switches the source:

- `ghcr.io/oceanbase`: the default.
- `docker.io/oceanbase`: also follows the Docker daemon's `registry-mirrors` setting.
- `quay.io/oceanbase`.
- A GHCR pull-through mirror you trust, such as `your-ghcr-mirror.example.com/oceanbase`.

Both images must exist under the new prefix and version before the stack restarts:

- If the registry publishes both images, run `docker compose pull`.
- If it publishes only Core, build and load the Gateway as described in [Gateway image](#gateway-image), tagged with the
  name Compose expects, `${PC_IMAGE_REGISTRY}/powercontext-gateway:${PC_VERSION}`. Then run `docker compose pull core`.
  A plain `docker compose pull` fails here, because it also tries to fetch the local-only Gateway tag from the
  registry.

### Upgrade and roll back

Core and Gateway upgrade together through `PC_VERSION`. A new Server refuses to start on a database that needs
migration, so a skipped migration makes Core exit and restart repeatedly while the Gateway waits; it does not modify
data. Embedded seekdb admits one process at a time, so the maintenance commands below run only after `docker compose
stop`. The `migrate` service
belongs to the `maintenance` profile and never starts with a plain `docker compose up`.

The cold backup is written to `PC_BACKUP_DIR` (default `docker/backups`). On Linux, create that directory for the
container user first, for example `sudo install -d -m 0700 -o 10001 -g 10001 backups`. Keep backups outside a Git
checkout or out of commits; they contain the full database.

Set `OLD` in the shell to the version being replaced, for example `1.6.3`; every command below that refers to it
refuses to run without it:

```bash
OLD=1.6.3
```

1. Set the new `PC_VERSION` in `.env` and make both images available before downtime. If the registry publishes both
   images, run `docker compose pull`. If it publishes only Core, first build and load the Gateway for the new version as
   `${PC_IMAGE_REGISTRY}/powercontext-gateway:${PC_VERSION}` (see [Gateway image](#gateway-image)), then run
   `docker compose pull core`.
2. Stop both services. Compose stops the Gateway before Core:

   ```bash
   docker compose stop
   ```

3. Make a cold backup of the whole data volume, including `seekdb` and `seekdb.pc-migration-state`:

   ```bash
   docker compose --profile maintenance run --rm --entrypoint sh migrate -c '
     tmp=$(mktemp "$1.tmp.XXXXXX") || exit 1
     tar -czf "$tmp" -C /data . && tar -tzf "$tmp" >/dev/null && mv -fT -- "$tmp" "$1" ||
       { rm -f -- "$tmp"; exit 1; }
   ' sh "/backup/pc-data-${OLD:?set OLD to the version being replaced}.tgz"
   ```

   The archive is written to a new temporary file beside the backup path and renamed to that path only after it is
   created and read back successfully. On failure the command deletes the temporary file, leaves any earlier backup for
   `OLD` untouched and exits non-zero; continue only if it succeeds. An interrupted run can leave a
   `pc-data-*.tgz.tmp.*` file behind; it was never confirmed as the backup, so delete it.

4. Check the schema with the new image and read `state` from the JSON output:

   ```bash
   docker compose --profile maintenance run --rm migrate server db-migrate status
   ```

   `ready` needs no migration; continue with step 6. `migration_required` continues with step 5. For any other state,
   stop and follow [database migrations](../docs/en/docs/operate/database-migrations.md).

5. Review a plan bound to the manual backup, then apply exactly that plan:

   ```bash
   docker compose --profile maintenance run --rm migrate server db-migrate plan --backup manual
   docker compose --profile maintenance run --rm migrate server db-migrate apply --backup manual \
     --plan-id PLAN_ID --backup-confirmed --maintenance-confirmed --yes \
     --backup-ref "/backup/pc-data-${OLD:?set OLD to the version being replaced}.tgz"
   docker compose --profile maintenance run --rm migrate server db-migrate verify
   ```

   `PLAN_ID` is the `plan_id` printed by `plan`. `--maintenance-confirmed` declares that no other writer uses the
   volume; the stopped `core` service satisfies this only when nothing else mounts `pc-data`.

6. Start the new version and confirm the chain:

   ```bash
   docker compose up -d
   curl --fail http://127.0.0.1:8787/v1/server-info
   ```

To roll back, set `PC_VERSION` in `.env` back to the value of `OLD`, then run the block below. It stops the services,
restores the backup into the data volume and starts them again:

```bash
backup="/backup/pc-data-${OLD:?set OLD to the version being replaced}.tgz" &&
  docker compose stop &&
  docker compose --profile maintenance run --rm --entrypoint sh migrate -c '
    tar -tzf "$1" >/dev/null && find /data -mindepth 1 -delete && tar -xzf "$1" -C /data
  ' sh "$backup" &&
  docker compose up -d
```

The restore clears the data volume only after the archive reads back successfully. Each step runs only if the previous
one succeeded, and a failed stop or restore makes the block exit non-zero without starting the services. If the stop
fails, nothing is restored; check `docker compose ps` before retrying. If the restore fails after a successful stop,
the services stay stopped and the data volume may be partially restored; fix the cause and run the block again before
starting them.

A restored backup discards every write made after it. A migration failure does not restore data automatically; retry
the reviewed plan or restore the backup as above.

## Build and publish images

`Build Docker image` remains a manual build-only workflow. It also supplies the reusable native Linux amd64 and
arm64 builds for `Publish Docker images`. Both architectures must pass real Server startup, HTTP writes and
container replacement with persistent volumes using embedded SeekDB and both SQLite overrides before publication.
The publisher loads these tested archives; it does not rebuild them. The Dockerfile comes from the selected workflow
revision, while the source, dependency lock and license declarations come from the selected release commit. This
allows current packaging fixes to apply when publishing an older release.

For version `1.6.2`, the default registry destinations are:

- `docker.io/oceanbase/powercontext:1.6.2`
- `quay.io/oceanbase/powercontext:1.6.2`
- `ghcr.io/oceanbase/powercontext:1.6.2`

Each version tag selects `linux/amd64` or `linux/arm64` automatically. Explicit `1.6.2-amd64` and `1.6.2-arm64`
tags are also published. These names describe the publication scheme; availability depends on a successful run.
The image contains the Server, CLI, embedded SeekDB and optional tracing exporter. The Gateway has its own image,
described in [Gateway image](#gateway-image); these workflows build and publish the Server image only.

After merging the workflows into the default branch:

1. Open **Actions → Publish Docker images → Run workflow** in `oceanbase/powercontext`.
2. Select the default branch and enter an existing published stable Release tag, such as `powercontext-v1.6.2`.
3. Leave `publish` unchecked for a build-and-test run with downloadable image archives and no registry login.
4. Check `publish` to push the tested images to all three registries. Check `latest` only when explicitly promoting
   that version to `latest`; it is unchecked by default, including for automatic releases.

The `Release` workflow calls the same publisher after both `release-verify` and `gateway-release-verify` succeed.
Automatic publication excludes prereleases and runs that skip upgrade acceptance. The release tag must contain the
updated workflow for the automatic path to run. Publishing an existing older Release can use the manual entry.
The tag resolves to a full commit SHA, the installed package version must match the Release version, and the tag is
checked again before publication. Manual publication is restricted to the default branch and the upstream repository.

Credentials are configured in this repository under **Settings → Secrets and variables → Actions**:

| Type | Name | Purpose |
| --- | --- | --- |
| Secret (repository or accessible organization secret) | `DOCKER_USERNAME`, `DOCKER_PASSWORD` | Write access to Docker Hub `oceanbase/powercontext` |
| Secret (repository or accessible organization secret) | `QUAY_IO_USERNAME`, `QUAY_IO_PASSWORD` | Write access to Quay `oceanbase/powercontext` |
| Automatic token | `GITHUB_TOKEN` | GHCR publication with job-level `packages: write` |
| Optional repository variables | `DOCKER_PUSH_BASE`, `QUAY_IO_PUSH_BASE` | Override the namespace; both default to the repository owner |

No personal access token, cross-repository dispatch secret, or enabling variable is required. If the GHCR package
already belongs to another repository, grant `oceanbase/powercontext` Actions write access in that package's settings.
For a newly created GHCR package, verify its visibility and set it public if anonymous pulls are required.
The Docker Hub and Quay credentials must actually permit writes to the target repositories; secret visibility alone
does not establish that permission. Use PowerContext as the publication owner and stop invoking the former
`docker-images` PowerContext publisher to avoid competing writes to the same tags.

Publication is serialized, but writes across registries are not atomic. A failure can leave some version tags published;
`latest` promotion starts only after every version index is verified. Re-run failed jobs within the 30-day artifact
retention period to reuse the tested images. After archives expire, start a new manual run to rebuild and retest.
If promotion itself fails, some registries may already have the new `latest`; rerun to complete it.

The image's OCI labels record the source repository, PowerContext package version, and source commit.
For a local build from a known snapshot, add `--build-arg POWERCONTEXT_SOURCE_REVISION=<full-git-sha>`
alongside the version build argument. If you omit the revision argument, the label is empty.
After loading or retagging the image, read these values with
`docker image inspect --format '{{json .Config.Labels}}' <image>`.

## Processing in several containers

The image includes the client of the Redis processing queue. To let several containers share background processing,
see [Processing in several processes](../docs/en/docs/operate/configuration.md#processing-in-several-processes).

## Optional observability

The image includes the optional OTLP/HTTP exporter. Tracing remains disabled unless configured. Use the installed
`powercontext observability up --server-mode docker` workflow to generate a monitoring stack and a business Compose
override, retaining the existing data volume. See
[connect an existing Server](../docs/en/docs/operate/reference-observability-stack.md).
