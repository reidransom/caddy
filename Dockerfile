FROM --platform=$BUILDPLATFORM caddy:2.11.2-builder@sha256:1ecefa333507828a592aaecc68d5f62a993787057429c04e9b0438a65c980a30 AS builder
ARG TARGETARCH
ENV GOARCH=$TARGETARCH XCADDY_PRINT_VERSION=0
COPY modules.txt /src/modules.txt
RUN set -euf; \
    set --; \
    for spec in $(sed 's/#.*//' /src/modules.txt); do \
        set -- "$@" --with "$spec"; \
    done; \
    xcaddy build v2.11.2 "$@"

FROM caddy:2.11.2@sha256:25cdc846626b62d05f6b633b9b40c2c9f6ef89b515dc76133cefd920f7dbe562
COPY --from=builder /usr/bin/caddy /usr/bin/caddy
