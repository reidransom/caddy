import argparse
import base64
import difflib
import hashlib
import json
import os
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from functools import cached_property
from itertools import count
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from pins import CADDY_RELEASE, DOCKERFILE, GO_VERSION, MODULES_FILE, PLATFORMS, ROOT, load_pins

CADDY_MODULE = "github.com/caddyserver/caddy/v2"
IMAGE_MANIFESTS = (
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
ACCEPT_MANIFESTS = ", ".join((*IMAGE_MANIFESTS,
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
))


def fetch(url, *, authorization=None, accept="application/json", payload=None):
    request = Request(url, headers={"Accept": accept})
    if authorization:
        request.add_unredirected_header("Authorization", authorization)
    if payload is not None:
        request.data = json.dumps(payload).encode()
        request.add_header("Content-Type", "application/json")
    with urlopen(request, timeout=20) as response:
        return response.read()


@dataclass(frozen=True)
class Upstream:
    proxy: str = "https://proxy.golang.org"
    registry: str = "https://registry-1.docker.io/v2/library/caddy"
    auth: str = "https://auth.docker.io/token?service=registry.docker.io&scope=repository:library/caddy:pull"

    def module_info(self, module, ref="@latest"):
        return json.loads(fetch(f"{self.proxy}/{module}/{ref}"))

    @cached_property
    def registry_auth(self):
        return "Bearer " + json.loads(fetch(self.auth))["token"]

    def image_digest(self, tag):
        authorization = self.registry_auth
        try:
            raw = fetch(f"{self.registry}/manifests/{tag}", authorization=authorization, accept=ACCEPT_MANIFESTS)
        except HTTPError as error:
            if error.code == 404:
                error.close()
                return None
            raise
        manifest = json.loads(raw)
        platforms = {
            f"{platform.get('os')}/{platform.get('architecture')}"
            for item in manifest.get("manifests", [])
            if item.get("mediaType") in IMAGE_MANIFESTS
            for platform in [item.get("platform", {})]
        }
        if not platforms.issuperset(PLATFORMS):
            return None
        return "sha256:" + hashlib.sha256(raw).hexdigest()


def version_key(version):
    if not re.fullmatch(GO_VERSION, version):
        raise ValueError(f"Unexpected Go module version: {version}")
    core, separator, prerelease = version[1:].partition("+")[0].partition("-")
    identifiers = tuple((0, int(part)) if part.isdigit() else (1, part) for part in prerelease.split("."))
    # Go pseudo-versions follow SemVer precedence, including their fixed-width timestamps.
    return tuple(map(int, core.split("."))), not separator, identifiers


def module_time(info):
    return datetime.fromisoformat(info["Time"].replace("Z", "+00:00"))


@dataclass(frozen=True)
class Proposal:
    kind: str
    title: str
    edits: tuple[tuple[str, str], ...]
    target: Path = DOCKERFILE

    @property
    def branch(self):
        target = "\n".join(new for _, new in self.edits)
        return f"deps/{self.kind}-{hashlib.sha256(target.encode()).hexdigest()[:16]}"

    def render(self, source):
        for old, new in self.edits:
            if old != new:
                source = re.sub(rf"^([ \t]*){re.escape(old)}([ \t]*(?:#.*)?)$",
                                lambda match: match[1] + new + match[2],
                                source, flags=re.MULTILINE)
        return source


def caddy_proposal(pins, upstream):
    latest = upstream.module_info(CADDY_MODULE)["Version"]
    versions = [pins.caddy]
    if re.fullmatch(rf"v{CADDY_RELEASE}", latest) and version_key(latest) > version_key(pins.caddy):
        versions.insert(0, latest)
    for version in versions:
        tag, old_tag = version[1:], pins.caddy[1:]
        builder = upstream.image_digest(tag + "-builder")
        runtime = upstream.image_digest(tag) if builder else None
        if not runtime:
            print(f"Caddy {version}: no builder/runtime pair supporting {', '.join(PLATFORMS)}", file=sys.stderr)
            continue
        if (version, builder, runtime) == (pins.caddy, pins.builder_digest, pins.runtime_digest):
            return None
        title = f"Bump Caddy to {version}" if version != pins.caddy else f"Refresh Caddy {version} image digests"
        return Proposal("caddy", title, (
            (f"FROM --platform=$BUILDPLATFORM caddy:{old_tag}-builder@{pins.builder_digest} AS builder",
             f"FROM --platform=$BUILDPLATFORM caddy:{tag}-builder@{builder} AS builder"),
            (f'xcaddy build {pins.caddy} "$@"', f'xcaddy build {version} "$@"'),
            (f"FROM caddy:{old_tag}@{pins.runtime_digest}", f"FROM caddy:{tag}@{runtime}"),
        ), target=DOCKERFILE)
    return None


def plan(pins, upstream):
    caddy = caddy_proposal(pins, upstream)
    if caddy:
        yield caddy
    versioned = [pin for pin in pins.modules if pin.version is not None]
    label_counts = Counter(pin.label for pin in versioned)
    for pin in versioned:
        old = pin.version
        latest = upstream.module_info(pin.module)
        new = latest["Version"]
        if version_key(new) <= version_key(old):
            continue
        if module_time(latest) < module_time(upstream.module_info(pin.module, f"@v/{old}.info")):
            continue
        if label_counts[pin.label] == 1:
            kind, name = pin.label, pin.label
        else:
            kind, name = re.sub(r"[^A-Za-z0-9._-]+", "-", pin.module), pin.module
        yield Proposal(kind, f"Bump {name} to {new}", (
            (f"{pin.module}@{old}", f"{pin.module}@{new}"),
        ), target=MODULES_FILE)


def git(*args, env=None, capture=False):
    return subprocess.run(["git", *args], cwd=ROOT, env=env, check=True, text=True,
                          stdout=subprocess.PIPE if capture else None).stdout


def propose(proposals):
    server = os.environ["GITHUB_SERVER_URL"].rstrip("/")
    repository = os.environ["GITHUB_REPOSITORY"]
    branch = os.environ["DEPENDENCY_BASE_BRANCH"]
    fork = os.environ["DEPENDENCY_BOT_FORK"]
    token = os.environ["DEPENDENCY_BOT_TOKEN"]
    if not token or fork.lower() == repository.lower():
        raise ValueError("Configure a bot fork distinct from the parent and a bot PAT")

    def api(path, payload=None):
        return json.loads(fetch(f"{server}/api/v1/repos/{path}", authorization=f"token {token}", payload=payload))

    fork_info = api(fork)
    if not fork_info["fork"] or fork_info["parent"]["full_name"].lower() != repository.lower():
        raise ValueError("DEPENDENCY_BOT_FORK must be a direct fork of the parent")
    owner = fork_info["owner"]["login"]
    fork_url = f"{server}/{fork_info['full_name']}.git"
    basic = base64.b64encode(f"{owner}:{token}".encode()).decode()
    git_env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_CONFIG_COUNT="2",
                   GIT_CONFIG_KEY_0=f"http.{fork_url}.extraHeader", GIT_CONFIG_VALUE_0=f"Authorization: Basic {basic}",
                   GIT_CONFIG_KEY_1="http.followRedirects", GIT_CONFIG_VALUE_1="false")

    seen, opened = set(), set()
    for page in count(1):
        query = urlencode(dict(state="all", poster=owner, page=page, limit=50))
        pull_requests = api(f"{repository}/pulls?{query}")
        if not pull_requests:
            break
        for pr in pull_requests:
            if pr["base"]["ref"] == branch and pr["head"]["repo_id"] == fork_info["id"]:
                ref = pr["head"]["ref"]
                seen.add(ref)
                if pr["state"] == "open":
                    opened.add(ref)

    sources = {path: path.read_text(encoding="utf-8") for path in {proposal.target for proposal in proposals}}
    base = git("rev-parse", "HEAD", capture=True).strip()
    for proposal in proposals:
        head = proposal.branch
        if head in seen or any(ref.startswith(f"deps/{proposal.kind}-") for ref in opened):
            print(f"{proposal.title}: already proposed or awaiting review")
            continue
        ref = f"refs/heads/{head}"
        if not git("ls-remote", "--refs", fork_url, ref, env=git_env, capture=True):
            git("switch", "--detach", base)
            proposal.target.write_text(proposal.render(sources[proposal.target]), encoding="utf-8")
            email = f"{owner}@noreply.{urlsplit(server).hostname}"
            git("-c", f"user.name={owner}", "-c", f"user.email={email}",
                "commit", "--only", "-m", proposal.title, "--", str(proposal.target.relative_to(ROOT)))
            git("push", "--no-follow-tags", fork_url, f"HEAD:{ref}", env=git_env)
        pr = api(f"{repository}/pulls", dict(
            base=branch, head=f"{owner}:{head}", title=proposal.title,
            body="Scheduled dependency proposal. Review the pinned versions and require the normal build and smoke checks before merging.",
        ))
        print(f"Opened {pr['html_url']}")


def main():
    parser = argparse.ArgumentParser(description="Show Dockerfile and modules.txt updates without writing anything by default.")
    parser.add_argument("--propose", action="store_true", help="Open pull requests from the configured bot fork (CI only).")
    args = parser.parse_args()
    proposals = list(plan(load_pins(), Upstream()))
    if not proposals:
        print("No dependency proposals.")
        return
    if args.propose:
        propose(proposals)
    else:
        for proposal in proposals:
            source = proposal.target.read_text(encoding="utf-8")
            name = str(proposal.target.relative_to(ROOT))
            print(proposal.title)
            sys.stdout.writelines(difflib.unified_diff(source.splitlines(keepends=True),
                                                      proposal.render(source).splitlines(keepends=True),
                                                      f"a/{name}", f"b/{name}"))


if __name__ == "__main__":
    main()
