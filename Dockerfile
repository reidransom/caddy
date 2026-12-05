FROM --platform=$BUILDPLATFORM caddy:2.11.2-builder@sha256:1ecefa333507828a592aaecc68d5f62a993787057429c04e9b0438a65c980a30 AS builder
ARG TARGETARCH
ENV GOARCH=$TARGETARCH XCADDY_PRINT_VERSION=0
COPY digitalocean/ /src/digitalocean/
RUN xcaddy build v2.11.2 \
    --with github.com/libdns/digitalocean@v0.0.0-20250606071607-dfa7af5c2e31 \
    --with caddy-dns.local/digitalocean=/src/digitalocean \
    --with github.com/caddy-dns/cloudflare@v0.2.4
COPY scripts/collect_notices.go /src/collect_notices.go
RUN GOARCH= go run /src/collect_notices.go /usr/bin/caddy > /tmp/THIRD_PARTY_NOTICES

FROM caddy:2.11.2@sha256:25cdc846626b62d05f6b633b9b40c2c9f6ef89b515dc76133cefd920f7dbe562
LABEL org.opencontainers.image.source="https://github.com/reidransom/caddy"
COPY --from=builder /usr/bin/caddy /usr/bin/caddy
COPY --from=builder /tmp/THIRD_PARTY_NOTICES /usr/share/licenses/caddy-dns/THIRD_PARTY_NOTICES
COPY LICENSE /usr/share/licenses/caddy-dns/LICENSE
COPY NOTICE /usr/share/licenses/caddy-dns/NOTICE
