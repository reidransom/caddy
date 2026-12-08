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
against `Dockerfile` and `modules.txt`, then adapts matching provider fixtures
from `fixtures/`. The containers cannot use the network. This checks config
compatibility, not DNS API access, ACME issuance, or token permissions.

## Set up Forgejo and the registry

- Enable Actions and Releases. Protect `main`: require a reviewed PR and a
  passing **Verify Caddy DNS image** check, with no direct or force pushes.
  Protect `v*` in **Settings → Tags**, allowing only release operators.
  Reserve same-repo writes for trusted users; Forgejo repo secrets are not
  ref-scoped. Untrusted contributors must use forks.
- Configure the `PR_RUNNER` and `RELEASE_RUNNER` Actions variables (defaulting
  to `docker`) and `CI_IMAGE` for a Linux/amd64 job container with Git, Node,
  Just, Python, `readelf` from binutils, and the Docker CLI/Buildx setup above.
  On amd64, register AArch64 emulation so both platform smoke checks can run.
  The release runner needs Forgejo Runner v7+ and serialized release execution.
  For untrusted PRs, isolate PR daemons from release credentials and daemons.
- Set the Forgejo Actions variable `GHCR_REPOSITORY` to
  `ghcr.io/<github-owner>/<repo>`. Set `GHCR_USERNAME` and `GHCR_TOKEN`
  in Actions secrets. Use a GitHub personal access token (classic) with
  `write:packages` and an account allowed to publish to that namespace.
  After the first push, link the package to the GitHub mirror and set the
  package visibility to **Public** in GitHub. Check that the digest pulls
  without signing in; the visibility of the repo does not set package visibility.
- To also push internally, set `INTERNAL_REGISTRY_REPO`,
  `INTERNAL_REGISTRY_USERNAME`, and `INTERNAL_REGISTRY_PASSWORD` in Forgejo
  Actions secrets. The repo value is `<registry-host>/<image-path>` with no
  scheme or tag. Leave all three unset to skip the internal push. Use a
  registry with HTTPS and give only the release job write access to each
  destination; enforce immutable tags only for `v*` release tags if supported
  by the registry, since floating tags are updated on each release.
- Enable Forgejo release attachments. Allow uploads of the native executable
  and checksum, including through the reverse proxy.

## GitHub mirror

- Set the Forgejo Actions variable `PUBLIC_MIRROR_REPO` to the public GitHub
  `owner/name`. Before the initial sync, review the history for public exposure
  and clear redistribution rights and notices for the source, image, and binaries.
- Store `PUBLIC_MIRROR_TOKEN` and `PUBLIC_RELEASE_TOKEN` as separate Forgejo
  Actions secrets. Use fine-grained tokens limited to this GitHub repo, with
  **Contents: Read and write**. The first pushes Git refs; the second manages
  release assets. Neither uses the GHCR credential.
- Use **Mirror reviewed source to GitHub**, not Forgejo's full push-mirror
  mode. It pushes only `main` without force; the release job pushes the
  validated tag before building. Keep GitHub read-only for contributors;
  submit changes to the Forgejo source. Retry a failed `main` sync by
  rerunning the mirror workflow.
- Release assets and images carry the repository `LICENSE`, `NOTICE`, an
  inventory of license and notice files for Go modules linked into each build,
  and `alpine-sources.tar.gz` (with `alpine-sources.tar.gz.sha256`) containing
  corresponding source archives and Alpine `APKBUILD` recipes for copyleft OS
  packages in the pinned runtime image.

## Dependency proposals

The weekly workflow needs a dedicated bot account with a fork of this
repository. The bot must not have parent write or merge access. Set
`DEPENDENCY_BOT_FORK` to `owner/fork` in the parent's Actions variables and
`DEPENDENCY_BOT_TOKEN` to the bot's `write:repository` PAT in its Actions
secrets. Limit the PAT to public repositories if this repo is public. The
token needs to push to the fork and open PRs against the parent.

Disable Actions on the fork. Allow its PR verification runs using Forgejo's
fork approval controls, and review the PRs normally. Caddy and its two image
digests in `Dockerfile` are reviewed together; each pinned module in
`modules.txt` is bumped independently. The updater does not merge PRs or create
release tags. To preview proposals without writing anything, run
`python3 scripts/update.py`.

## Release and roll back

1. After reviewing and merging changes, push a protected tag on the reviewed
   commit, for example `v2.11.2-r1`. The `v` version must match `xcaddy build`
   in `Dockerfile`. Start the revision at `r1` for each Caddy version; advance it
   for plugin or packaging changes on that version. Never reuse a published tag.
2. The tag job builds one multi-platform image, smokes both variants, and
   extracts each static executable with a SHA-256 checksum and notices. It
   pushes the immutable release tag to GHCR, verifies the pulled digest against
   the tested image, then updates and verifies the floating `<major>.<minor>`,
   `<major>`, and `latest` tags (for example `2.11`, `2`, and `latest`) against
   that same digest before publishing the Forgejo release with native assets.
   The GitHub release waits for the matching mirrored tag, uploads the same
   assets from Forgejo, and publishes the draft only after verifying every
   asset. Users can pull the floating tags or pin the canonical
   `ghcr.io/<owner>/<repo>@sha256:…` digest in container configuration. The
   optional internal push uses the same tested image and tags, and its address
   is not included in release notes.
3. Roll back by pinning the previous release tag or digest, or reinstalling the
   previous release's executable after verifying its checksum. Do not retag an
   existing `v*` release. If asset upload fails, the Forgejo release stays a
   draft and the `v*` image tag cannot be replaced. Recover the executable from
   the verified digest in the job log before completing the draft.
   If only the internal push fails, the GHCR image and Forgejo release are
   already published. Recover from the verified GHCR digest rather than
   rerunning public publication.

If only GitHub release publication failed, check out the exact Forgejo tag
in a clean worktree. If the tag is missing on GitHub, fetch `origin/main`
from Forgejo and run `bash scripts/mirror_source.sh <release-tag>` with
`GHCR_REPOSITORY`, `PUBLIC_MIRROR_REPO`, and `PUBLIC_MIRROR_TOKEN` set. Set
`FORGEJO_API_URL`, `FORGEJO_REPOSITORY`, `FORGEJO_TOKEN` (read access),
`GHCR_REPOSITORY`, `PUBLIC_MIRROR_REPO`, and `PUBLIC_RELEASE_TOKEN` in the
environment, then run:

```sh
python3 scripts/github_release.py --tag v2.11.2-r1
```

This finishes a matching draft or verifies a matching published release. It
does not rebuild, push an image, retag, or replace a published asset.
