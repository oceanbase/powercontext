# syntax=docker/dockerfile:1.7

# The Gateway image packages the released pc-gateway executable; it does not compile Rust. The build context is a
# directory with one verified release extraction per Docker architecture:
#
#   <context>/amd64/{pc-gateway,LICENSE,manifest.json,README.md}  <- x86_64-unknown-linux-gnu
#   <context>/arm64/{pc-gateway,LICENSE,manifest.json,README.md}  <- aarch64-unknown-linux-gnu
#
# Produce each directory with `scripts/gateway_distribution.py verify --extract-to <context>/<arch>`, which checks the
# archive checksum, manifest, binary digest and `--version` identity first. The repository's .dockerignore excludes
# dist/, so pass the extraction directory as the build context instead of the repository root (see docker/README.md).

# distroless/cc provides glibc, libgcc and CA certificates without a shell or package manager. Pin the multi-platform
# index digest so rebuilding a release does not silently change the base.
FROM gcr.io/distroless/cc-debian12@sha256:e5d81ddde149641e2a9ba55be4545bc125c67de07508b03ba4c22e6eb0ded5aa

ARG TARGETARCH
ARG POWERCONTEXT_VERSION
ARG POWERCONTEXT_SOURCE_REVISION
LABEL org.opencontainers.image.title="PowerContext Gateway" \
      org.opencontainers.image.source="https://github.com/oceanbase/powercontext" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.version="${POWERCONTEXT_VERSION}" \
      org.opencontainers.image.revision="${POWERCONTEXT_SOURCE_REVISION}"

# Files stay root-owned so the runtime user cannot replace the executable.
COPY --chmod=0755 ${TARGETARCH}/pc-gateway /usr/local/bin/pc-gateway
COPY --chmod=0644 ${TARGETARCH}/LICENSE ${TARGETARCH}/manifest.json /usr/share/doc/powercontext-gateway/

# Same UID/GID as the Server image: Core's private UDS (directory 0700, socket 0600) accepts only its own user.
USER 10001:10001

# A non-loopback listener requires PC_GATEWAY_API_KEY; the process exits at startup without it.
ENV PC_GATEWAY_LISTEN=0.0.0.0:8787
EXPOSE 8787

# No HEALTHCHECK: the image has no shell or HTTP client. Probe GET /healthz from outside the container.
ENTRYPOINT ["/usr/local/bin/pc-gateway"]
