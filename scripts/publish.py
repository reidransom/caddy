import argparse
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from pins import CADDY_RELEASE, DIGEST, PLATFORMS, load_pins

PRODUCTION_REPO = "registry.example.invalid/caddy-dns"
ELF_MACHINE = {"linux/amd64": "Advanced Micro Devices X86-64", "linux/arm64": "AArch64"}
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
    actual = docker("image", "inspect", "--format", "{{.Id}}", ref, capture=True, config=config).strip()
    if actual != image_id:
        raise ReleaseError(f"{ref} resolved to {actual!r}; expected {image_id}")
    for platform in PLATFORMS:
        actual = docker("image", "inspect", "--platform", platform, "--format", "{{.Os}}/{{.Architecture}}",
                        ref, capture=True, config=config).strip()
        if actual != platform:
            raise ReleaseError(f"{ref} resolved to {actual!r}; expected {platform}")


def package_binary(image_id, directory, platform):
    binary = directory / f"caddy-{platform.replace('/', '-')}"
    container = docker("create", "--pull=never", "--platform", platform, image_id, capture=True).strip()
    try:
        docker("cp", "--follow-link", f"{container}:/usr/bin/caddy", str(binary))
    finally:
        docker("rm", "--volumes", container)
    binary.chmod(0o755)
    elf = subprocess.check_output(
        ["readelf", "--wide", "--file-header", "--program-headers", "--dynamic", binary],
        env={**os.environ, "LC_ALL": "C"}, text=True,
    )
    if not re.search(rf"^\s*Machine:\s+{ELF_MACHINE[platform]}$", elf, re.MULTILINE):
        raise ReleaseError(f"{binary.name} is not a {platform} executable")
    if re.search(r"^\s*INTERP\b|\(NEEDED\)", elf, re.MULTILINE):
        raise ReleaseError(f"{binary.name} requires a dynamic loader or shared libraries")

    checksum = directory / f"{binary.name}.sha256"
    digest = hashlib.sha256()
    with binary.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    checksum.write_text(f"{digest.hexdigest()}  {binary.name}\n", encoding="ascii")
    return binary, checksum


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

    def request(self, path, payload=None, *, method=None, body=None, headers=None):
        headers = dict(headers or {}, Authorization=f"token {self.token}", Accept="application/json")
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload).encode()
        return open_request(Request(self.url + path, data=body, headers=headers, method=method), timeout=60)

    def create(self, notes, assets):
        with self.request("/releases", {
            "tag_name": self.tag,
            "target_commitish": self.commit,
            "name": self.tag,
            "body": notes,
            "draft": True,
        }) as response:
            if response.status != 201:
                raise ReleaseError(f"Forgejo draft creation returned HTTP {response.status}, expected 201")
            release = f"/releases/{json.load(response)['id']}"

        for asset in assets:
            with asset.open("rb") as body:
                with self.request(f"{release}/assets?name={quote(asset.name, safe='')}", body=body, headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(asset.stat().st_size),
                }) as response:
                    if response.status != 201:
                        raise ReleaseError(f"uploading {asset.name} returned HTTP {response.status}, expected 201")

        with self.request(release, {"draft": False}, method="PATCH") as response:
            if response.status != 200:
                raise ReleaseError(f"publishing Forgejo release returned HTTP {response.status}, expected 200")


def release_notes(ref, pins):
    return (f"Pull the verified image ({', '.join(PLATFORMS)}):\n\n"
            f"```sh\ndocker pull {ref}\n```\n\n"
            "For a native install, download `caddy-linux-amd64` or `caddy-linux-arm64` and its "
            "matching `.sha256` file. Run `sha256sum --check` on the checksum file before installing.\n\n"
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
    with TemporaryDirectory(dir=args.notes_file.parent if args.local_http else None) as config:
        assets = [asset for platform in PLATFORMS for asset in package_binary(args.image_id, Path(config), platform)]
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
        for platform in PLATFORMS:
            docker("pull", "--platform", platform, canonical, config=config)
        require_image(canonical, args.image_id, config=config)

        notes = release_notes(canonical, pins)
        # Keep the verified reference and versions in the log even if metadata creation fails.
        print(notes, end="", flush=True)
        if release is not None:
            release.create(notes, assets)
        else:
            for asset in assets:
                asset.replace(args.notes_file.parent / asset.name)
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
    publish_parser.add_argument("--notes-file", type=Path, help="write fixture notes and assets locally instead of to Forgejo")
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
