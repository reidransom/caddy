import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from alpine_sources import SourceArchiveError, package_alpine_sources
from pins import CADDY_RELEASE, DIGEST, PLATFORMS, ROOT, load_pins

REPO_PATH = r"[a-z0-9]+(?:[._/-][a-z0-9]+)*"
NOTICE_NAMES = ("LICENSE", "NOTICE", "THIRD_PARTY_NOTICES")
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


def validate_registry(repo, local_http, *, internal=False):
    if local_http:
        match = re.fullmatch(rf"(?:localhost|127\.0\.0\.1):([0-9]{{1,5}})/{REPO_PATH}", repo)
        if match and 0 < int(match[1]) <= 65535:
            return
        raise ReleaseError("--local-http requires a loopback registry repository with an explicit port")
    if internal:
        match = re.fullmatch(rf"([a-z0-9-]+(?:\.[a-z0-9-]+)+)(?::([0-9]{{1,5}}))?/{REPO_PATH}", repo)
        if match and match[1] != "ghcr.io" and (not match[2] or 0 < int(match[2]) <= 65535):
            return
        raise ReleaseError("INTERNAL_REGISTRY_REPO must be a non-GHCR registry hostname and repository path")
    if not re.fullmatch(rf"ghcr\.io/[a-z0-9]+(?:-[a-z0-9]+)*/{REPO_PATH}", repo):
        raise ReleaseError("GHCR_REPOSITORY must be ghcr.io/<owner>/<image>")


def registry_authorization(repo, username, password):
    basic = "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
    host, name = repo.split("/", 1)
    if host != "ghcr.io":
        return basic
    # A write-scoped token can probe for tag absence before the package exists.
    query = urlencode({"service": host, "scope": f"repository:{name}:pull,push"})
    request = Request(f"https://ghcr.io/token?{query}", headers={"Authorization": basic})
    with open_request(request, timeout=15) as response:
        token = json.load(response).get("token")
    if not token:
        raise ReleaseError("GHCR did not return a registry token")
    return f"Bearer {token}"


def registry_manifest(repo, tag, local_http, authorization):
    host, name = repo.split("/", 1)
    scheme = "http" if local_http else "https"
    headers = {"Accept": MANIFEST_TYPES}
    if authorization:
        headers["Authorization"] = authorization
    request = Request(f"{scheme}://{host}/v2/{name}/manifests/{tag}", headers=headers)
    return open_request(request, timeout=15)


def require_absent(repo, tag, local_http, authorization=None):
    ref = f"{repo}:{tag}"
    try:
        with registry_manifest(repo, tag, local_http, authorization) as response:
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


def resolve_digest(repo, tag, local_http, authorization=None):
    with registry_manifest(repo, tag, local_http, authorization) as response:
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
    notice = binary.with_suffix(".NOTICES")
    container = docker("create", "--pull=never", "--platform", platform, image_id, capture=True).strip()
    try:
        docker("cp", "--follow-link", f"{container}:/usr/bin/caddy", str(binary))
        docker("cp", "--follow-link", f"{container}:/usr/share/licenses/caddy-dns/THIRD_PARTY_NOTICES", str(notice))
    finally:
        docker("rm", "--volumes", container)
    if notice.stat().st_size == 0:
        raise ReleaseError(f"{notice.name} is empty")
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
    return binary, checksum, notice


class ForgejoRelease:
    def __init__(self, tag):
        ref = f"refs/tags/{tag}"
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
            remote_tag = json.load(response)
            remote_commit = (remote_tag.get("commit") or {}).get("sha")
            if remote_commit != self.commit or (tag_object != self.commit and remote_tag.get("id") != tag_object):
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


def floating_tags(caddy_version):
    match = re.fullmatch(rf"v({CADDY_RELEASE})", caddy_version)
    if not match:
        raise ReleaseError(f"cannot derive floating tags from {caddy_version!r}")
    major, minor, _ = match[1].split(".")
    return (f"{major}.{minor}", major, "latest")


def release_notes(ref, pins):
    repo = ref.split("@", 1)[0]
    tags = ", ".join(f"`{repo}:{tag}`" for tag in floating_tags(pins.caddy))
    return (f"Pull the verified image ({', '.join(PLATFORMS)}):\n\n"
            f"```sh\ndocker pull {ref}\n```\n\n"
            f"Floating tags updated to this digest: {tags}.\n\n"
            "For a native install, download `caddy-linux-amd64` or `caddy-linux-arm64` and its "
            "matching `.sha256` and `.NOTICES` files. Run `sha256sum --check` on the checksum file "
            "before installing. Corresponding Alpine base-image copyleft sources are attached as "
            "`alpine-sources.tar.gz` with `alpine-sources.tar.gz.sha256`.\n\n"
            f"- Caddy: `{pins.caddy}`\n"
            f"- `dns.providers.digitalocean`: in-repo adapter using `github.com/libdns/digitalocean` "
            f"backend `{pins.digitalocean}`\n"
            f"- `dns.providers.cloudflare`: `{pins.cloudflare}`\n")


def require_source_image(image_id):
    if not re.fullmatch(DIGEST, image_id):
        raise ReleaseError("--image-id must be an immutable SHA-256 image ID")
    require_image(image_id, image_id)


def push_verified_image(args, pins, config, username, password):
    authorization = None
    if not args.local_http:
        host = args.repo.split("/", 1)[0]
        authorization = registry_authorization(args.repo, username, password)
        # Prevent the CLI from detecting a host-level credential helper.
        (Path(config) / "config.json").write_text(json.dumps({"auths": {host: {}}}), encoding="utf-8")
        docker("login", "--username", username, "--password-stdin", host, stdin=password + "\n", config=config)
    tagged = f"{args.repo}:{args.tag}"
    docker("image", "tag", args.image_id, tagged, config=config)
    # A registry-side immutable tag or exclusive release writer prevents races.
    require_absent(args.repo, args.tag, args.local_http, authorization)
    # Keep the tested image index intact, including any BuildKit attestations.
    docker("push", tagged, config=config)
    digest = resolve_digest(args.repo, args.tag, args.local_http, authorization)
    canonical = f"{args.repo}@{digest}"
    for platform in PLATFORMS:
        docker("pull", "--platform", platform, canonical, config=config)
    require_image(canonical, args.image_id, config=config)
    for alias in floating_tags(pins.caddy):
        alias_ref = f"{args.repo}:{alias}"
        docker("image", "tag", args.image_id, alias_ref, config=config)
        docker("push", alias_ref, config=config)
        alias_digest = resolve_digest(args.repo, alias, args.local_http, authorization)
        if alias_digest != digest:
            raise ReleaseError(f"{alias_ref} resolved to {alias_digest}; expected {digest}")
    return canonical


def publish(args, pins, username="", password=""):
    require_source_image(args.image_id)
    if args.local_http:
        if args.notes_file is None:
            raise ReleaseError("--local-http publishing requires --notes-file")
        release = None
    else:
        if args.notes_file is not None:
            raise ReleaseError("--notes-file is only for --local-http; production notes go to Forgejo")
        release = ForgejoRelease(args.tag)
    with TemporaryDirectory(dir=args.notes_file.parent if args.local_http else None) as config:
        assets = [asset for platform in PLATFORMS for asset in package_binary(args.image_id, Path(config), platform)]
        assets.extend(package_alpine_sources(args.image_id, Path(config)))
        canonical = push_verified_image(args, pins, config, username, password)

        notes = release_notes(canonical, pins)
        # Keep the verified reference and versions in the log even if metadata creation fails.
        print(notes, end="", flush=True)
        if release is not None:
            notices = [ROOT / name for name in NOTICE_NAMES if (ROOT / name).is_file()]
            all_assets = assets + notices
            release.create(notes, all_assets)
            if args.export_assets_dir is not None:
                args.export_assets_dir.mkdir(parents=True, exist_ok=True)
                for asset in all_assets:
                    (args.export_assets_dir / asset.name).write_bytes(asset.read_bytes())
        else:
            for asset in assets:
                asset.replace(args.notes_file.parent / asset.name)
            args.notes_file.write_text(notes, encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description="Publish the exact smoke-tested Caddy DNS image")
    subcommands = parser.add_subparsers(dest="command", required=True)
    check_parser = subcommands.add_parser("check", help="validate the release tag and public repository")
    publish_parser = subcommands.add_parser("publish", help="push to GHCR and record the verified digest")
    mirror_parser = subcommands.add_parser("mirror", help="push the tested image to the internal registry")
    for command in (check_parser, publish_parser, mirror_parser):
        command.add_argument("--tag", required=True)
        command.add_argument("--repo", required=True)
        command.add_argument("--local-http", action="store_true", help="use an anonymous loopback registry only")
    for command in (publish_parser, mirror_parser):
        command.add_argument("--image-id", required=True)
    publish_parser.add_argument("--notes-file", type=Path, help="write fixture notes and assets locally instead of to Forgejo")
    publish_parser.add_argument("--export-assets-dir", type=Path, help="also copy verified release assets to a directory for downstream GitHub publication")
    args = parser.parse_args()
    try:
        pins = load_pins()
        validate_tag(args.tag, pins)
        internal = args.command == "mirror"
        validate_registry(args.repo, args.local_http, internal=internal)
        if args.command == "check":
            return
        username = os.environ.pop("REGISTRY_USERNAME", "")
        password = os.environ.pop("REGISTRY_PASSWORD", "")
        if not args.local_http:
            if os.getenv("FORGEJO_EVENT_NAME") != "push" or os.getenv("FORGEJO_REF") != f"refs/tags/{args.tag}":
                raise ReleaseError("production publication requires a Forgejo tag push")
            if not username or not password:
                raise ReleaseError("registry publication requires both username and password")
        if internal:
            require_source_image(args.image_id)
            with TemporaryDirectory() as config:
                push_verified_image(args, pins, config, username, password)
        else:
            publish(args, pins, username, password)
    except (ReleaseError, SourceArchiveError, OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Release failed: {error}\n")


if __name__ == "__main__":
    main()
