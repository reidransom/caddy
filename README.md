# pfly Caddy

A Caddy build with Cloudflare and DigitalOcean DNS support for ACME DNS-01.

Private services over Tailscale have become ubiquitous in homelab setups that need real domains and HTTPS without exposing anything to the public internet. This build includes the Cloudflare DNS module (cheap domain registration with solid API support) along with DigitalOcean DNS so Caddy can issue certificates via DNS-01 out of the box.

## Use a release

Run the published image from GHCR using the `latest`, `2.11`, or `2` tag:

```sh
docker run -d --name caddy \
  -p 80:80 -p 443:443 -p 443:443/udp \
  -v "$PWD/Caddyfile:/etc/caddy/Caddyfile:ro" \
  -v caddy_data:/data \
  -v caddy_config:/config \
  ghcr.io/reidransom/caddy:latest
```

To track a minor or major release line, use `ghcr.io/reidransom/caddy:2.11` or `ghcr.io/reidransom/caddy:2` instead of `latest`. Supply DNS credentials at runtime (for example with `-e`); none are included in the image.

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

The smoke check verifies the Caddy and module versions from [modules.txt](modules.txt) and adapts matching provider fixtures offline. To customize DNS providers or Caddy modules in a fork, edit [modules.txt](modules.txt) with pinned `module@version` entries and rebuild.

See [RELEASING.md](RELEASING.md) for CI setup, publishing, and rollback.
