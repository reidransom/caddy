# Caddy DNS

A Linux/amd64 Caddy image with the DigitalOcean and Cloudflare DNS modules for ACME DNS-01. It keeps upstream Caddy's startup and filesystem defaults. Caddy, the base images, and both modules are pinned in the [Dockerfile](Dockerfile).

## Use a release

Copy the digest-pinned `registry.example.invalid/caddy-dns@sha256:…` reference from the Forgejo release notes. Use that reference in your container configuration so releases and rollbacks are explicit. Supply DNS credentials at runtime; none are included in the image.

### Install without Docker

On Linux/amd64, download `caddy-linux-amd64` and `caddy-linux-amd64.sha256` from the same Forgejo release. Verify the checksum and install to your user bin directory:

```sh
sha256sum --check caddy-linux-amd64.sha256 &&
  install -Dm755 caddy-linux-amd64 "$HOME/.local/bin/caddy"
```

Run `"$HOME/.local/bin/caddy" version` to check the install.

## Build and verify locally

Requires Docker with Buildx, Just, and Python 3.10+.

```sh
just build
just smoke
```

The smoke check verifies the Caddy and module versions and adapts a Caddyfile for each provider offline. It does not contact DNS providers or request certificates.

See [RELEASING.md](RELEASING.md) for CI setup, publishing, and rollback.
