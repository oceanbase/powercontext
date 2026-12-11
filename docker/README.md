# PowerContext Server container

Build the image from the root of a Git checkout:

```bash
if ! POWERCONTEXT_VERSION=$(uvx --from hatchling --with hatch-vcs hatchling version) || [ -z "$POWERCONTEXT_VERSION" ]; then
  printf '%s\n' 'Could not resolve the PowerContext version. Check the Git checkout or use the source archive instructions.' >&2
  exit 1
fi
docker build \
  --file docker/Dockerfile \
  --build-arg "POWERCONTEXT_VERSION=${POWERCONTEXT_VERSION}" \
  --tag powercontext-server:local \
  .
```

### Build from a source archive

A source archive has no `.git` metadata. Before exporting it, check out the exact revision you plan to archive
and record the package version with the Hatchling command above. After extracting it, export that recorded version
as `POWERCONTEXT_VERSION` and run the following from the archive root containing `docker/Dockerfile`.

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

The manually triggered `Build Docker image` GitHub workflow builds downloadable Linux amd64 and arm64 image
archives. It does not publish images to a container registry.

## Optional observability

The image includes the optional OTLP/HTTP exporter. Tracing remains disabled unless configured. Use the installed
`powercontext observability up --server-mode docker` workflow to generate a monitoring stack and a business Compose
override, retaining the existing data volume. See
[connect an existing Server](../docs/en/docs/operate/reference-observability-stack.md).
