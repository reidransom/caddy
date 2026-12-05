import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from alpine_sources import ARCHIVE_NAME, ARCHIVE_SHA256_NAME
from pins import DIGEST, PLATFORMS, ROOT, load_pins
from publish import NOTICE_NAMES, ReleaseError, open_request, release_notes, validate_registry, validate_tag


class HTTPSRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        https_origin(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


download_request = build_opener(HTTPSRedirect()).open


def https_origin(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None:
        raise ReleaseError("release API and download URLs must use HTTPS without user information")
    return parsed.hostname, parsed.port or 443


def repository(value):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9][A-Za-z0-9_.-]*", value):
        raise ReleaseError("repository must be owner/name")
    return value


class API:
    def __init__(self, url, authorization, headers=None):
        self.url = url
        self.authorization = authorization
        self.headers = {"Authorization": authorization, "Accept": "application/json", **(headers or {})}

    def request(self, path, payload=None, *, method=None, asset=None, upload_url=None):
        url = (upload_url or self.url) + path
        headers = self.headers.copy()
        if asset is not None:
            headers.update({"Content-Type": "application/octet-stream", "Content-Length": str(asset.stat().st_size)})
            with asset.open("rb") as stream:
                with open_request(Request(url, data=stream, headers=headers), timeout=60) as response:
                    return json.load(response)
        data = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode()
        with open_request(Request(url, data=data, headers=headers, method=method), timeout=15) as response:
            return None if response.status == 204 else json.load(response)

    def download(self, url, *, destination=None):
        if https_origin(url) != https_origin(self.url):
            raise ReleaseError("release asset URL is outside the source origin")
        request = Request(url, headers={"Accept": "application/octet-stream"})
        # A signed storage redirect must not receive the release API token.
        request.add_unredirected_header("Authorization", self.authorization)
        with download_request(request, timeout=60) as response:
            if destination is None:
                return sha256(response)
            with destination.open("wb") as stream:
                return sha256(response, stream)


def sha256(source, destination=None):
    digest = hashlib.sha256()
    for chunk in iter(lambda: source.read(1024 * 1024), b""):
        digest.update(chunk)
        if destination is not None:
            destination.write(chunk)
    return digest.hexdigest()


def attachments(items):
    by_name = {item["name"]: item for item in items}
    if len(by_name) != len(items):
        raise ReleaseError("release has duplicate asset names")
    return by_name


def from_forgejo(api, tag, commit, tag_object, ghcr_repo, pins, directory, *, local_assets_dir=None):
    source_tag = api.request(f"/tags/{tag}")
    source_commit = (source_tag.get("commit") or {}).get("sha")
    if source_commit != commit or (tag_object != commit and source_tag.get("id") != tag_object):
        raise ReleaseError("Forgejo tag does not match the local release tag")
    source = api.request(f"/releases/tags/{tag}")
    if source["draft"] or source["tag_name"] != tag:
        raise ReleaseError("Forgejo release is not published for the requested tag")
    refs = re.findall(rf"^docker pull ({re.escape(ghcr_repo)}@{DIGEST})$", source["body"], re.MULTILINE)
    if len(refs) != 1:
        raise ReleaseError("Forgejo release does not contain exactly one verified GHCR digest for the configured package")

    binaries = [f"caddy-{platform.replace('/', '-')}" for platform in PLATFORMS]
    notices = [name for name in NOTICE_NAMES if (ROOT / name).is_file()]
    expected = (
        [name + suffix for name in binaries for suffix in ("", ".sha256", ".NOTICES")]
        + [ARCHIVE_NAME, ARCHIVE_SHA256_NAME]
        + notices
    )
    source_files = attachments(source["assets"])
    digests = {}
    for name in expected:
        asset = source_files.get(name)
        if asset is None or asset.get("type") != "attachment":
            raise ReleaseError(f"Forgejo release has no attached {name}")
        path = directory / name
        if local_assets_dir is not None:
            local_file = local_assets_dir / name
            if not local_file.is_file():
                raise ReleaseError(f"local assets directory is missing {name}")
            with local_file.open("rb") as src, path.open("wb") as dst:
                digests[name] = sha256(src, dst)
        else:
            digests[name] = api.download(asset["browser_download_url"], destination=path)
        if path.stat().st_size != asset["size"]:
            raise ReleaseError(f"Forgejo download size mismatch for {name}")
    for name in binaries:
        checksum = f"{digests[name]}  {name}\n".encode("ascii")
        with (directory / f"{name}.sha256").open("rb") as stream:
            if stream.read(len(checksum) + 1) != checksum:
                raise ReleaseError(f"Forgejo checksum mismatch for {name}")
        notice = directory / f"{name}.NOTICES"
        if notice.stat().st_size == 0:
            raise ReleaseError(f"Forgejo attachment {notice.name} is empty")
    source_checksum = f"{digests[ARCHIVE_NAME]}  {ARCHIVE_NAME}\n".encode("ascii")
    if (directory / ARCHIVE_NAME).stat().st_size == 0:
        raise ReleaseError(f"Forgejo attachment {ARCHIVE_NAME} is empty")
    with (directory / ARCHIVE_SHA256_NAME).open("rb") as stream:
        if stream.read(len(source_checksum) + 1) != source_checksum:
            raise ReleaseError(f"Forgejo checksum mismatch for {ARCHIVE_NAME}")
    for name in notices:
        with (ROOT / name).open("rb") as stream:
            if sha256(stream) != digests[name]:
                raise ReleaseError(f"Forgejo attachment differs from the reviewed {name}")
    # Do not copy arbitrary Forgejo notes or additional attachments to the public repo.
    return release_notes(refs[0], pins), digests


def require_github_tag(api, tag, commit, timeout=120):
    deadline = time.monotonic() + timeout
    while True:
        try:
            obj = api.request(f"/git/ref/tags/{tag}")["object"]
            break
        except HTTPError as error:
            with error:
                if error.code != 404:
                    raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ReleaseError(f"GitHub tag {tag} did not arrive from Forgejo") from None
            time.sleep(min(5, remaining))
    for _ in range(8):
        if obj["type"] != "tag":
            break
        obj = api.request(f"/git/tags/{obj['sha']}")["object"]
    if obj["type"] != "commit" or obj["sha"] != commit:
        raise ReleaseError(f"GitHub tag {tag} does not match the Forgejo release commit")


def find_release(api, tag):
    # List releases instead of looking up by tag: this includes writable drafts.
    page = 1
    found = None
    while True:
        releases = api.request(f"/releases?per_page=100&page={page}")
        for release in releases:
            if release["tag_name"] == tag:
                if found is not None:
                    raise ReleaseError(f"GitHub has more than one release for {tag}")
                found = release
        if len(releases) < 100:
            return found
        page += 1


def verify_asset(api, asset, name, digest):
    if asset["state"] == "uploaded":
        actual = asset.get("digest")
        if not actual:
            actual = "sha256:" + api.download(f"{api.url}/releases/assets/{asset['id']}")
        if actual == f"sha256:{digest}":
            return
    raise ReleaseError(f"GitHub release asset {name} differs from the verified Forgejo asset")


def publish_github(api, upload_url, tag, commit, notes, directory, digests):
    require_github_tag(api, tag, commit)
    release = find_release(api, tag)
    if release is None:
        require_github_tag(api, tag, commit, timeout=0)
        release = api.request("/releases", {
            "tag_name": tag, "target_commitish": commit, "name": tag, "body": notes, "draft": True,
        })
    elif release["name"] != tag or release["body"] != notes or release["prerelease"]:
        raise ReleaseError(f"GitHub release {tag} has conflicting metadata")

    existing = attachments(release["assets"])
    if existing.keys() - digests.keys():
        raise ReleaseError(f"GitHub release {tag} has unexpected assets")
    if not release["draft"] and existing.keys() != digests.keys():
        raise ReleaseError(f"published GitHub release {tag} has missing assets")
    stalled = set()
    for name, asset in existing.items():
        if release["draft"] and asset["state"] == "starter" and asset["size"] == 0:
            stalled.add(name)
        else:
            verify_asset(api, asset, name, digests[name])
    if release["draft"]:
        for name in digests:
            if name in stalled:
                api.request(f"/releases/assets/{existing[name]['id']}", method="DELETE")
            elif name in existing:
                continue
            uploaded = api.request(f"/releases/{release['id']}/assets?name={quote(name, safe='')}",
                                   asset=directory / name, upload_url=upload_url)
            if uploaded["name"] != name:
                raise ReleaseError(f"GitHub renamed asset {name} during upload")
            verify_asset(api, uploaded, name, digests[name])
        require_github_tag(api, tag, commit, timeout=0)
        release = api.request(f"/releases/{release['id']}", {"draft": False}, method="PATCH")
        if release["draft"]:
            raise ReleaseError(f"GitHub release {tag} is still a draft")
    return release["html_url"]


def env(name):
    if not (value := os.getenv(name)):
        raise ReleaseError(f"missing {name}")
    return value


def main():
    parser = argparse.ArgumentParser(description="Publish or recover a GitHub release from verified Forgejo assets.")
    parser.add_argument("--tag", required=True)
    parser.add_argument("--assets-dir", type=Path, help="read verified assets from a local directory after checking Forgejo release metadata")
    args = parser.parse_args()
    try:
        pins = load_pins()
        validate_tag(args.tag, pins)
        ref = f"refs/tags/{args.tag}"
        tag_object = subprocess.check_output(["git", "rev-parse", "--verify", ref], text=True).strip()
        commit = subprocess.check_output(["git", "rev-parse", "--verify", f"{ref}^{{commit}}"], text=True).strip()
        if subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip() != commit:
            raise ReleaseError("check out the Forgejo release tag before publishing its assets")
        ghcr_repo = env("GHCR_REPOSITORY")
        validate_registry(ghcr_repo, local_http=False)
        source_url = env("FORGEJO_API_URL").rstrip("/")
        https_origin(source_url)
        source = API(f"{source_url}/repos/{repository(env('FORGEJO_REPOSITORY'))}", f"token {env('FORGEJO_TOKEN')}")
        target_repo = repository(env("PUBLIC_MIRROR_REPO"))
        target = API(f"https://api.github.com/repos/{target_repo}", f"Bearer {env('PUBLIC_RELEASE_TOKEN')}",
                     {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"})
        with TemporaryDirectory() as work:
            directory = Path(work)
            notes, digests = from_forgejo(source, args.tag, commit, tag_object, ghcr_repo, pins, directory,
                                          local_assets_dir=args.assets_dir)
            url = publish_github(target, f"https://uploads.github.com/repos/{target_repo}", args.tag, commit,
                                 notes, directory, digests)
        print(url)
    except HTTPError as error:
        with error:
            sys.exit(f"GitHub release failed: {error}")
    except (ReleaseError, OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        sys.exit(f"GitHub release failed: {error}")


if __name__ == "__main__":
    main()
