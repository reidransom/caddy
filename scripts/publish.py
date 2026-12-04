import argparse
import json
import os
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from pins import CADDY_RELEASE, DIGEST, load_pins

PRODUCTION_REPO = "registry.example.invalid/caddy-dns"
PLATFORM = "linux/amd64"
MANIFEST_TYPES = ", ".join((
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
))


class ReleaseError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


open_request = build_opener(NoRedirect()).open


def validate_tag(tag, pins):
    match = re.fullmatch(rf"(v{CADDY_RELEASE})-r[1-9][0-9]*", tag)
    if not match or len(tag) > 128:
        raise ReleaseError("expected a v<major>.<minor>.<patch>-r<positive revision> release tag")
    if match[1] != pins.caddy:
        raise ReleaseError(f"release tag {tag} does not match Caddy pin {pins.caddy}")


def validate_registry(repo, local_http):
    if local_http:
        match = re.fullmatch(
            r"(?:localhost|127\.0\.0\.1):([0-9]{1,5})/[a-z0-9]+(?:[._/-][a-z0-9]+)*", repo
        )
        if match and 0 < int(match[1]) <= 65535:
            return
        raise ReleaseError("--local-http requires a loopback registry repository with an explicit port")
    if repo != PRODUCTION_REPO:
        raise ReleaseError(f"expected {PRODUCTION_REPO}; use --local-http for a disposable registry")


def registry_manifest(repo, tag, local_http):
    host, name = repo.split("/", 1)
    scheme = "http" if local_http else "https"
    request = Request(f"{scheme}://{host}/v2/{name}/manifests/{tag}", headers={"Accept": MANIFEST_TYPES})
    return open_request(request, timeout=15)


def require_absent(repo, tag, local_http):
    ref = f"{repo}:{tag}"
    try:
        with registry_manifest(repo, tag, local_http) as response:
            if response.status == 200:
                raise ReleaseError(f"refusing to overwrite existing registry tag {ref}")
            raise ReleaseError(f"cannot confirm {ref} is absent: registry returned HTTP {response.status}")
    except HTTPError as error:
        with error:
            if error.code == 404:
                try:
                    payload = json.load(error)
                except ValueError:
                    payload = None
                errors = payload.get("errors") if isinstance(payload, dict) else None
                if (isinstance(errors, list) and len(errors) == 1 and isinstance(errors[0], dict)
                        and errors[0].get("code") in ("MANIFEST_UNKNOWN", "NAME_UNKNOWN")):
                    return
            raise ReleaseError(f"cannot confirm {ref} is absent: unexpected registry HTTP {error.code}") from error


def resolve_digest(repo, tag, local_http):
    with registry_manifest(repo, tag, local_http) as response:
        digest = response.headers.get("Docker-Content-Digest", "")
        if response.status != 200 or not re.fullmatch(DIGEST, digest):
            raise ReleaseError(f"registry did not resolve {repo}:{tag} to a SHA-256 digest")
        return digest


def docker(*args, config=None, capture=False, stdin=None):
    command = ["docker"]
    if config is not None:
        command.extend(("--config", config))
    command.extend(args)
    try:
        return subprocess.run(command, check=True, text=True, input=stdin,
                              stdout=subprocess.PIPE if capture else None).stdout
    except subprocess.CalledProcessError as error:
        raise ReleaseError(f"docker {args[0]} failed (exit {error.returncode})") from error


def require_image(ref, image_id, config=None):
    actual = docker("image", "inspect", "--format", "{{.Id}} {{.Os}}/{{.Architecture}}", ref,
                    capture=True, config=config).strip()
    if actual != f"{image_id} {PLATFORM}":
        raise ReleaseError(f"{ref} resolved to {actual!r}; expected {image_id} {PLATFORM}")


class ForgejoRelease:
    def __init__(self, tag):
        ref = f"refs/tags/{tag}"
        if os.getenv("FORGEJO_EVENT_NAME") != "push" or os.getenv("FORGEJO_REF") != ref:
            raise ReleaseError("production publication requires a Forgejo tag push")
        api = os.getenv("FORGEJO_API_URL", "").rstrip("/")
        repo = os.getenv("FORGEJO_REPOSITORY", "").split("/")
        self.token = os.getenv("FORGEJO_TOKEN")
        url = urlsplit(api)
        if url.scheme != "https" or not url.hostname or len(repo) != 2 or not all(repo) or not self.token:
            raise ReleaseError("missing HTTPS Forgejo API URL, repository, or automatic token")
        self.url = f"{api}/repos/{quote(repo[0], safe='')}/{quote(repo[1], safe='')}"
        self.tag = tag
        self.commit = subprocess.check_output(["git", "rev-parse", "--verify", "HEAD"], text=True).strip()
        tag_object = subprocess.check_output(["git", "rev-parse", "--verify", ref], text=True).strip()
        with self.request(f"/tags/{tag}") as response:
            if json.load(response)["id"] != tag_object:
                raise ReleaseError(f"Forgejo tag {tag} changed since checkout")
        try:
            with self.request(f"/releases/tags/{tag}"):
                raise ReleaseError(f"a Forgejo release already exists for {tag}")
        except HTTPError as error:
            with error:
                if error.code != 404:
                    raise

    def request(self, path, data=None):
        headers = {"Authorization": f"token {self.token}", "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(data).encode()
        return open_request(Request(self.url + path, data=data, headers=headers), timeout=15)

    def create(self, notes):
        with self.request("/releases", {
            "tag_name": self.tag,
            "target_commitish": self.commit,
            "name": self.tag,
            "body": notes,
        }) as response:
            if response.status != 201:
                raise ReleaseError(f"Forgejo release creation returned HTTP {response.status}, expected 201")


def release_notes(ref, pins):
    return (f"Pull the verified `{PLATFORM}` image:\n\n"
            f"```sh\ndocker pull {ref}\n```\n\n"
            f"- Caddy: `{pins.caddy}`\n"
            f"- `dns.providers.digitalocean`: `{pins.digitalocean}`\n"
            f"- `dns.providers.cloudflare`: `{pins.cloudflare}`\n")


def publish(args, pins, username="", password=""):
    if not re.fullmatch(DIGEST, args.image_id):
        raise ReleaseError("--image-id must be an immutable SHA-256 image ID")
    if args.local_http:
        if args.notes_file is None:
            raise ReleaseError("--local-http publishing requires --notes-file")
        release = None
    else:
        if args.notes_file is not None:
            raise ReleaseError("--notes-file is only for --local-http; production notes go to Forgejo")
        if not username or not password:
            raise ReleaseError("REGISTRY_USERNAME and REGISTRY_PASSWORD must be set for publication")
        release = ForgejoRelease(args.tag)

    require_image(args.image_id, args.image_id)
    tagged = f"{args.repo}:{args.tag}"
    with TemporaryDirectory() as config:
        if release is not None:
            host = args.repo.split("/", 1)[0]
            # Prevent the CLI from detecting a host-level credential helper.
            (Path(config) / "config.json").write_text(json.dumps({"auths": {host: {}}}), encoding="utf-8")
            docker("login", "--username", username, "--password-stdin", host, stdin=password + "\n", config=config)
        docker("image", "tag", args.image_id, tagged, config=config)
        # Re-check after login and local tagging. Server immutability or an exclusive
        # release writer is required because the registry's push is not conditional.
        require_absent(args.repo, args.tag, args.local_http)
        # Keep the tested image index intact, including any BuildKit attestations.
        docker("push", tagged, config=config)
        digest = resolve_digest(args.repo, args.tag, args.local_http)
        canonical = f"{args.repo}@{digest}"
        docker("pull", "--platform", PLATFORM, canonical, config=config)
        require_image(canonical, args.image_id, config=config)

    notes = release_notes(canonical, pins)
    # Keep the verified reference and versions in the log even if metadata creation fails.
    print(notes, end="", flush=True)
    if release is not None:
        release.create(notes)
    else:
        args.notes_file.write_text(notes, encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description="Publish the exact smoke-tested Caddy DNS image")
    subcommands = parser.add_subparsers(dest="command", required=True)
    check_parser = subcommands.add_parser("check", help="validate the release tag and verify it is unpublished")
    publish_parser = subcommands.add_parser("publish", help="push by image ID and record the verified digest")
    for command in (check_parser, publish_parser):
        command.add_argument("--tag", required=True)
        command.add_argument("--repo", default=PRODUCTION_REPO)
        command.add_argument("--local-http", action="store_true", help="use an anonymous loopback registry only")
    publish_parser.add_argument("--image-id", required=True)
    publish_parser.add_argument("--notes-file", type=Path, help="write fixture release notes locally instead of to Forgejo")
    args = parser.parse_args()
    try:
        pins = load_pins()
        validate_tag(args.tag, pins)
        validate_registry(args.repo, args.local_http)
        if args.command == "check":
            require_absent(args.repo, args.tag, args.local_http)
        else:
            username = os.environ.pop("REGISTRY_USERNAME", "")
            password = os.environ.pop("REGISTRY_PASSWORD", "")
            publish(args, pins, username, password)
    except (ReleaseError, OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Release failed: {error}\n")


if __name__ == "__main__":
    main()
