#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 1 ]]; then
  echo 'Usage: bash scripts/mirror_source.sh <main|release-tag>' >&2
  exit 1
fi
if [[ ! "${PUBLIC_MIRROR_REPO:-}" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*$ || -z "${PUBLIC_MIRROR_TOKEN:-}" ]]; then
  echo 'Set PUBLIC_MIRROR_REPO and PUBLIC_MIRROR_TOKEN before enabling mirroring.' >&2
  exit 1
fi

main=refs/remotes/origin/main
if [[ "$1" == main ]]; then
  refspec="$main:refs/heads/main"
else
  python3 scripts/publish.py check --tag "$1" --repo "${GHCR_REPOSITORY:-}"
  ref="refs/tags/$1"
  commit=$(git rev-parse --verify "$ref^{commit}")
  git merge-base --is-ancestor "$commit" "$main"
  refspec="$ref:$ref"
fi

url="https://github.com/$PUBLIC_MIRROR_REPO.git"
GITHUB_MIRROR_AUTH="Authorization: Basic $(printf 'x-access-token:%s' "$PUBLIC_MIRROR_TOKEN" | base64 -w 0)" \
  GIT_TERMINAL_PROMPT=0 git -c http.followRedirects=false \
  --config-env="http.$url.extraHeader=GITHUB_MIRROR_AUTH" push --no-follow-tags "$url" "$refspec"
