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
archive_dir=$(mktemp -d) || exit 1
git archive --format=tar --output="$archive_dir/source.tar" HEAD || exit 1
mkdir "$archive_dir/source" || exit 1
tar -xf "$archive_dir/source.tar" -C "$archive_dir/source" || exit 1
cd "$archive_dir/source" || exit 1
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
The image contains the Server, CLI, embedded SeekDB and optional tracing exporter. It does not bundle the Gateway.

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
