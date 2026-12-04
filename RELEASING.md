# Caddy DNS releases

The image keeps upstream Caddy's startup and filesystem defaults. It adds the
DigitalOcean and Cloudflare DNS modules. Only Linux/amd64 is published.

## Verify locally

Requires Docker with Buildx, Just, and Python 3.10 or newer.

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
  Git, Node, Just, Python, and Docker Buildx. The release runner needs Forgejo
  Runner v7+. Run PRs in disposable, credential-free environments with their
  own daemons; never share a daemon with the release runner.
  Use a single release runner with one job slot.
- Confirm the release runner can pull from Docker Hub and push to
  `registry.example.invalid/caddy-dns`. Keep reads of that namespace public and give
  only release CI write access. Configure immutable tags if the registry
  supports them. Otherwise ensure the serialized release runner is the only
  writer to this namespace. Set `REGISTRY_USERNAME` and `REGISTRY_PASSWORD`
  in the repo's Actions secrets.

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
2. The tag job builds once, smokes that image, pushes it, and checks the digest
   pulled back from the registry against the tested image. Use the canonical
   `registry.example.invalid/caddy-dns@sha256:…` from the release notes, not the tag, in
   downstream configuration. No `latest` tag is published.
3. Roll back downstream by restoring the previous digest. Do not retag an
   existing release. If a run pushed a tag but failed to record the release,
   investigate before releasing again; the existing tag will not be replaced.
