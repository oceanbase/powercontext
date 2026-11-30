# CI package download cache

The service in `scripts/ci_package_cache.py` shares Debian, Ubuntu and Python
packages, pinned Python interpreters and Rust toolchain downloads across
independent CI containers. It stores original distribution files, while clients
still create fresh environments and execute their real installers. It does not
share installed environments, test results or sessions.

Build from the repository root:

```sh
docker build -f deploy/ci-package-cache/Dockerfile -t powercontext-package-cache .
```

Deploy the resulting image with a persistent volume mounted at `/cache` and
port 8080 reachable from the nested task containers. Preserve the volume when
replacing the service. The process needs write access to that directory. Use
the image digest in the deployment and retain the source revision with the
deployment record.

Set `PC_CI_PACKAGE_CACHE_ENDPOINT` on internal runner templates to the reachable
service base URL. The shared Harbor workflow selects its `/pypi/simple/` index
and Debian repository routes. Explicit task mirror overrides take precedence;
unconfigured runners retain their existing mirror behavior. The endpoint is
infrastructure configuration, not a repository-specific URL in each job.

| Route | Behavior |
| --- | --- |
| `/pypi/simple/<project>/` | Refresh package metadata and route file links through the service, preserving hashes and compatibility/yanked attributes. |
| `/pypi/packages/...` | Persist complete wheels, source distributions and distribution metadata. |
| `/debian/...`, `/debian-security/...` | Preserve signed repository bytes; persist package files and content-addressed indexes while refreshing mutable metadata. |
| `/ubuntu/...`, `/ubuntu-security/...` | Preserve Ubuntu repository signatures and metadata bytes; persist pool files and by-hash indexes while revalidating release metadata. |
| `/python-build-standalone/<release>/<file>` | Persist files from date-pinned Python standalone releases; preserve the caller's original artifact hash checks. |
| `/rustup/dist/...` | Persist dated or version-pinned component archives and their checksums. Revalidate channel manifests/checksums and undated nightly archives. |
| `/healthz` | Service readiness. |

An immutable object has one fill owner; concurrent requests for that object
wait for the same result. Other objects can download concurrently. Aliyun is
the first upstream for package files and Debian/Ubuntu repositories, with official
fallback owned by the same fill operation. Python package metadata uses the
official Simple index first and Aliyun as fallback, so a successful but stale
mirror index does not hide a newly released version. File links still use the
shared cache and prefer Aliyun for the large distribution files.
Python standalone releases use npmmirror before the original GitHub release;
Rust distributions use rsproxy before the official Rust distribution service.
These are fixed repository routes, not an arbitrary URL download proxy.
Mutable indexes retain their upstream ETag or Last-Modified validator. Later
requests revalidate them, reuse the stored body on HTTP 304, and replace it on
HTTP 200; concurrent requests share an in-flight validation. There is no TTL
that hides a new index version, and unchanged large indexes are not repeatedly
transferred from upstream. Validators belong to the exact upstream that issued
them; fallback does not reuse another origin's validator.
Incomplete transfers are not published. The guarantee applies while the
object remains in this persistent store; deleting the store requires new fills.

HTTP cache endpoints are trusted only for the configured host by the internal
installers. Upstream HTTPS and the installers' package hash and repository
signature verification remain enabled. Do not route an arbitrary package URL
through this service without a supported repository route.

For a Linux native build, select the Ubuntu routes without changing the original
distribution, components or signing keys. Point `RUSTUP_DIST_SERVER` at the
service base URL plus `/rustup`; rustup appends `/dist/...` and retains its
manifest and component verification. A Python standalone consumer replaces only
the transport prefix with `/python-build-standalone/`, retaining the original
release URL, version and SHA-256 in its input records. Raw download caches must
not substitute prepared inputs or built candidates for fresh production and
relocation acceptance.

The service completes a cold fill before responding, so cache-backed pip and
uv installers use a 180-second socket read budget. This accommodates a shared
fill and origin fallback without changing Harbor's 360-second setup deadline
or any test deadline. Explicit `PIP_DEFAULT_TIMEOUT` / `PIP_TIMEOUT` and
`UV_HTTP_TIMEOUT` runner settings take precedence. Direct mirror installations
retain their existing socket timeout behavior.

Validate from fresh nested containers with empty client caches: simultaneous
installs must share artifact fills, subsequent installs and a service restart
must reuse them, and new upstream versions must remain visible. Index requests
are distinct from immutable artifact fetches. Inspect the service's structured
events alongside the real installer logs and the complete Harbor evaluation.
