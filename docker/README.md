# PowerContext Server container

## Build the image

Build from a Git checkout at the repository root. Hatchling reads the package version from Git metadata:

```bash
POWERCONTEXT_VERSION=$(uvx --from hatchling --with hatch-vcs hatchling version) || {
  echo "Could not determine POWERCONTEXT_VERSION from Git metadata. For a source archive without .git, resolve the version in a Git checkout and pass it explicitly; see below." >&2
  exit 1
}
test -n "${POWERCONTEXT_VERSION}" || {
  echo "Hatchling returned an empty POWERCONTEXT_VERSION." >&2
  exit 1
}
docker build \
  --file docker/Dockerfile \
  --build-arg "POWERCONTEXT_VERSION=${POWERCONTEXT_VERSION}" \
  --tag powercontext-server:local \
  .
```

### Build from a source archive without `.git`

A `git archive` export contains no Git metadata, so Hatchling cannot resolve the package version inside the extracted archive. Resolve the version in a full Git checkout at the commit to build, export that commit, then pass the version explicitly to the archive build:

```bash
# In a Git checkout at the commit to build:
POWERCONTEXT_VERSION=$(uvx --from hatchling --with hatch-vcs hatchling version) || {
  echo "Could not resolve POWERCONTEXT_VERSION in the Git checkout. Check out the target commit with its tags before archiving." >&2
  exit 1
}
git archive --format=tar --output=/tmp/powercontext-src.tar HEAD

# In the extracted archive root, which has no .git:
rm -rf /tmp/powercontext-src
mkdir -p /tmp/powercontext-src
tar -xf /tmp/powercontext-src.tar -C /tmp/powercontext-src
cd /tmp/powercontext-src
test -n "${POWERCONTEXT_VERSION}" || {
  echo "POWERCONTEXT_VERSION is empty: pass the package version resolved from the Git checkout." >&2
  exit 1
}
docker build \
  --file docker/Dockerfile \
  --build-arg "POWERCONTEXT_VERSION=${POWERCONTEXT_VERSION}" \
  --tag powercontext-server:local \
  .
```

Do not run the automatic Hatchling version command in the extracted archive. It exits with status 1 and empty output because there is no Git metadata, so the build argument would be empty.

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
