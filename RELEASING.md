# Caddy DNS releases

The image keeps upstream Caddy's startup and filesystem defaults. It adds the
DigitalOcean and Cloudflare DNS modules. Releases support Linux/amd64 and Linux/arm64.

## Verify locally

Requires Docker 28+ with Buildx, the containerd image store, and support for
running both amd64 and arm64 containers, plus Just and Python 3.10 or newer.

```sh
just test
just build
just smoke
```

`just smoke <local-image-or-digest>` checks Caddy and module versions
against `Dockerfile`, then adapts one Caddyfile per provider. The containers
cannot use the network. This checks config compatibility, not DNS API access,
ACME issuance, or token permissions.

## Set up Forgejo and the registry

- Enable Actions and Releases. Protect `main`: require a reviewed PR and a
  passing **Verify Caddy DNS image** check, with no direct or force pushes.
  Protect `v*` in **Settings → Tags**, allowing only release operators.
  Reserve same-repo writes for trusted users; Forgejo repo secrets are not
  ref-scoped. Untrusted contributors must use forks.
- Provide PR and release Linux/amd64 runners with
  Git, Node, Just, Python, and the Docker setup above. On amd64, register
  AArch64 emulation so both platform smoke checks can run. The release runner needs Forgejo
  Runner v7+ and `readelf` from binutils. Run PRs in disposable,
  credential-free environments with their own daemons; never share a
  daemon with the release runner. Use a single release runner with one job slot.
- Confirm the release runner can pull from Docker Hub and push to
  `registry.example.invalid/caddy-dns`. Keep reads of that namespace public and give
  only release CI write access. Configure immutable tags if the registry
  supports them. Otherwise ensure the serialized release runner is the only
  writer to this namespace. Set `REGISTRY_USERNAME` and `REGISTRY_PASSWORD`
  in the repo's Actions secrets.
- Enable Forgejo release attachments. Allow uploads of the native executable
  and checksum, including through the reverse proxy.

## Dependency proposals

The weekly workflow needs a dedicated bot account with a fork of this
repository. The bot must not have parent write or merge access. Set
`DEPENDENCY_BOT_FORK` to `owner/fork` in the parent's Actions variables and
`DEPENDENCY_BOT_TOKEN` to the bot's `write:repository` PAT in its Actions
secrets. Limit the PAT to public repositories if this repo is public. The
token needs to push to the fork and open PRs against the parent.

Disable Actions on the fork. Allow its PR verification runs using Forgejo's
fork approval controls, and review the PRs normally. Caddy and its two image
digests are reviewed together; the DNS module bumps are reviewed separately.
The updater does not merge PRs or create release tags. To preview proposals
without writing anything, run `python3 scripts/update.py`.

## Release and roll back

1. After reviewing and merging changes, push a protected tag on the reviewed
   commit, for example `v2.11.2-r1`. The `v` version must match `xcaddy build`
   in `Dockerfile`. Start the revision at `r1` for each Caddy version; advance it
   for plugin or packaging changes on that version. Never reuse a published tag.
2. The tag job builds one multi-platform image, smokes both variants, and
   extracts each static executable with a SHA-256 checksum. It pushes the
   image, verifies the pulled registry digest against the tested image, and
   publishes the Forgejo release only after attaching both native builds and checksums.
   Use the canonical `registry.example.invalid/caddy-dns@sha256:…` from the release
   notes in container configuration. No `latest` tag is published.
3. Roll back by restoring the previous digest or reinstalling the previous
   release's executable after verifying its checksum. Do not retag an
   existing release. If asset upload fails, the Forgejo release stays a draft
   and the image tag cannot be replaced. Recover the executable from the
   verified digest in the job log before completing the draft.
