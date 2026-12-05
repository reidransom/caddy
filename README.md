# Caddy DNS

A Linux/amd64 and Linux/arm64 Caddy image with DigitalOcean and Cloudflare DNS support for ACME DNS-01. It keeps upstream Caddy's startup and filesystem defaults. The [Dockerfile](Dockerfile) pins Caddy, its base images, the Cloudflare plugin, and the backend for the local DigitalOcean adapter.

## Use a release

On the GitHub mirror, open the linked **Packages** entry and copy the digest-pinned `ghcr.io/reidransom/caddy@sha256:…` reference. Pin that digest in your container configuration so rollbacks are explicit. Supply DNS credentials at runtime; none are included in the image.

### Install without Docker

On a Raspberry Pi 3, 4, or 5 running 64-bit Raspberry Pi OS, download `caddy-linux-arm64` and `caddy-linux-arm64.sha256` from the same GitHub release. Use `caddy-linux-amd64` and its checksum on an x86-64 host. The matching `.NOTICES` asset contains third-party license texts. Verify the checksum before installing:

```sh
sha256sum --check caddy-linux-arm64.sha256 &&
  install -Dm755 caddy-linux-arm64 "$HOME/.local/bin/caddy"
```

Run `"$HOME/.local/bin/caddy" version` to check the install.

## Build and verify locally

Requires Docker 28+ with Buildx, the containerd image store, and support for running both amd64 and arm64 containers, plus Just and Python 3.10+.

```sh
just build
just smoke
```

The smoke check verifies the Caddy and module versions and adapts a Caddyfile for each provider offline. It does not contact DNS providers or request certificates.

See [RELEASING.md](RELEASING.md) for CI setup, publishing, and rollback.
