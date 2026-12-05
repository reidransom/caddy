import argparse
import gzip
import hashlib
import io
import os
import re
import subprocess
import tarfile
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from pins import PLATFORMS

ARCHIVE_NAME = "alpine-sources.tar.gz"
ARCHIVE_SHA256_NAME = f"{ARCHIVE_NAME}.sha256"
COPYLEFT_LICENSE = re.compile(r"\b(?:A?L?GPL|MPL)\b", re.IGNORECASE)
APORTS_ARCHIVE_URL = (
    "https://gitlab.alpinelinux.org/alpine/aports/-/archive/"
    "{commit}/aports-{commit}.tar.gz?path={repo}/{origin}"
)
DISTFILES_URL = "https://distfiles.alpinelinux.org/distfiles/{branch}/{filename}"


class SourceArchiveError(Exception):
    pass


@dataclass(frozen=True)
class ApkPackage:
    origin: str
    version: str
    license: str
    commit: str


def parse_apk_db(text):
    packages = {}
    for block in text.strip().split("\n\n"):
        fields = {}
        for line in block.splitlines():
            if len(line) >= 2 and line[1] == ":":
                fields[line[0]] = line[2:]
        license_expr = fields.get("L", "")
        if not COPYLEFT_LICENSE.search(license_expr):
            continue
        origin = fields.get("o") or fields.get("P", "")
        version = fields.get("V", "")
        commit = fields.get("c", "")
        if not origin or not version or not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise SourceArchiveError(f"incomplete Alpine APK metadata for {origin or '<unknown>'!r}")
        pkg = ApkPackage(origin=origin, version=version, license=license_expr, commit=commit)
        existing = packages.get(origin)
        if existing is not None and existing != pkg:
            raise SourceArchiveError(f"conflicting Alpine metadata for {origin}: {existing} vs {pkg}")
        packages[origin] = pkg
    return sorted(packages.values(), key=lambda p: p.origin)


def alpine_branch(release_text):
    match = re.match(r"^([0-9]+\.[0-9]+)\.[0-9]+", release_text.strip())
    if not match:
        raise SourceArchiveError(f"unexpected /etc/alpine-release: {release_text!r}")
    return f"v{match[1]}"


def parse_apkbuild_sha512sums(apkbuild_text):
    match = re.search(r'^sha512sums="([^"]*)"', apkbuild_text, re.MULTILINE)
    if not match:
        return {}
    sums = {}
    for line in match[1].splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2 or not re.fullmatch(r"[0-9a-fA-F]{128}", parts[0]):
            raise SourceArchiveError(f"malformed sha512sums entry in APKBUILD: {line!r}")
        sums[parts[1].strip()] = parts[0].lower()
    return sums


def parse_apkbuild_vars(apkbuild_text):
    values = {}
    for key in ("pkgname", "pkgver", "pkgrel", "_pkgver", "_ver", "url"):
        match = re.search(rf'^{key}=(?:"([^"]*)"|\'([^\']*)\'|([^\s#]+))', apkbuild_text, re.MULTILINE)
        if match:
            values[key] = next(g for g in match.groups() if g is not None)
    return values


def expand_vars(value, variables):
    def replace(match):
        name = match[1] or match[2]
        return variables.get(name, match[0])

    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)", replace, value)


def parse_apkbuild_sources(apkbuild_text):
    variables = parse_apkbuild_vars(apkbuild_text)
    match = re.search(r'^source="([^"]*)"', apkbuild_text, re.MULTILINE)
    if not match:
        return {}
    urls = {}
    for token in match[1].split():
        expanded = expand_vars(token.strip(), variables)
        if "::" in expanded:
            filename, url = expanded.split("::", 1)
            if url.startswith(("https://", "http://")):
                urls[filename] = url
        elif expanded.startswith(("https://", "http://")):
            filename = expanded.rsplit("/", 1)[-1]
            urls[filename] = expanded
    return urls


def sha512_file(path):
    digest = hashlib.sha512()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def download_bytes(url, *, timeout=60):
    request = Request(url, headers={"User-Agent": "caddy-release-packager"})
    with urlopen(request, timeout=timeout) as response:
        return response.read()


def download_to(url, destination, *, timeout=120):
    request = Request(url, headers={"User-Agent": "caddy-release-packager"})
    with urlopen(request, timeout=timeout) as response, destination.open("wb") as out:
        for chunk in iter(lambda: response.read(1024 * 1024), b""):
            out.write(chunk)


def inspect_image_alpine(image_id, *, docker_runner=None):
    run = docker_runner or (lambda *args: subprocess.check_output(["docker", *args], text=True))
    release = None
    merged = {}
    for platform in PLATFORMS:
        container = run("create", "--pull=never", "--platform", platform, image_id).strip()
        try:
            with TemporaryDirectory() as tmp:
                tmp_path = Path(tmp)
                rel_path = tmp_path / "alpine-release"
                db_path = tmp_path / "installed"
                run("cp", "--follow-link", f"{container}:/etc/alpine-release", str(rel_path))
                run("cp", "--follow-link", f"{container}:/lib/apk/db/installed", str(db_path))
                cur_release = rel_path.read_text(encoding="utf-8").strip()
                if release is None:
                    release = cur_release
                elif release != cur_release:
                    raise SourceArchiveError(f"Alpine release mismatch across platforms: {release} vs {cur_release}")
                for pkg in parse_apk_db(db_path.read_text(encoding="utf-8")):
                    prev = merged.get(pkg.origin)
                    if prev is not None and prev != pkg:
                        raise SourceArchiveError(f"Alpine package mismatch across platforms for {pkg.origin}")
                    merged[pkg.origin] = pkg
        finally:
            run("rm", "--volumes", container)
    if not release or not merged:
        raise SourceArchiveError("could not inspect Alpine packages from container image")
    return release, sorted(merged.values(), key=lambda p: p.origin)


def fetch_aports_dir(pkg, destination, *, downloader=download_bytes):
    last_error = None
    for repo in ("main", "community"):
        url = APORTS_ARCHIVE_URL.format(commit=pkg.commit, repo=repo, origin=pkg.origin)
        try:
            archive_bytes = downloader(url)
        except HTTPError as error:
            last_error = error
            error.close()
            if error.code == 404:
                continue
            raise
        prefix = f"/{repo}/{pkg.origin}/"
        extracted = 0
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tar:
            for member in tar.getmembers():
                if not member.isfile():
                    continue
                idx = member.name.find(prefix)
                if idx < 0:
                    continue
                rel = member.name[idx + len(prefix):]
                if not rel or rel.startswith("/") or ".." in Path(rel).parts:
                    raise SourceArchiveError(f"unsafe path {member.name!r} in aports archive for {pkg.origin}")
                target = destination / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                with tar.extractfile(member) as src, target.open("wb") as out:
                    out.write(src.read())
                extracted += 1
        if extracted > 0 and (destination / "APKBUILD").is_file():
            return repo
    raise SourceArchiveError(f"could not fetch Alpine aports for {pkg.origin}@{pkg.commit}: {last_error}")


def fetch_distfile(filename, branch, upstream_url, destination, *, file_downloader=download_to):
    candidates = [
        DISTFILES_URL.format(branch=branch, filename=filename),
        DISTFILES_URL.format(branch="edge", filename=filename),
    ]
    if upstream_url:
        candidates.append(upstream_url)
    errors = []
    for url in candidates:
        try:
            file_downloader(url, destination)
            return url
        except (HTTPError, OSError) as error:
            errors.append(f"{url}: {error}")
    raise SourceArchiveError(f"could not download source {filename}: {'; '.join(errors)}")


def write_deterministic_tar_gz(source_root, output_path):
    files = sorted(p for p in source_root.rglob("*") if p.is_file())
    with output_path.open("wb") as raw_out:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw_out, mtime=0) as gz:
            with tarfile.open(fileobj=gz, mode="w", format=tarfile.PAX_FORMAT) as tar:
                for path in files:
                    rel = path.relative_to(source_root).as_posix()
                    info = tarfile.TarInfo(name=f"alpine-sources/{rel}")
                    info.size = path.stat().st_size
                    info.mtime = 0
                    info.mode = 0o644
                    info.uid = 0
                    info.gid = 0
                    info.uname = ""
                    info.gname = ""
                    with path.open("rb") as src:
                        tar.addfile(info, src)


def package_alpine_sources(image_id, output_dir, *, docker_runner=None, bytes_downloader=download_bytes,
                           file_downloader=download_to):
    output_dir = Path(output_dir)
    release, packages = inspect_image_alpine(image_id, docker_runner=docker_runner)
    branch = alpine_branch(release)
    manifest_lines = [
        f"Alpine Linux {release} ({branch}) copyleft corresponding source archive",
        "",
    ]
    with TemporaryDirectory() as stage_tmp:
        stage = Path(stage_tmp)
        for pkg in packages:
            pkg_dir = stage / f"{pkg.origin}-{pkg.version}"
            pkg_dir.mkdir(parents=True, exist_ok=True)
            repo = fetch_aports_dir(pkg, pkg_dir, downloader=bytes_downloader)
            apkbuild = (pkg_dir / "APKBUILD").read_text(encoding="utf-8")
            sums = parse_apkbuild_sha512sums(apkbuild)
            source_urls = parse_apkbuild_sources(apkbuild)
            manifest_lines.append(f"Package: {pkg.origin} {pkg.version}")
            manifest_lines.append(f"License: {pkg.license}")
            manifest_lines.append(f"Aports: {repo}/{pkg.origin} @ {pkg.commit}")
            for filename, expected_sha512 in sorted(sums.items()):
                local_path = pkg_dir / filename
                if not local_path.is_file():
                    fetch_distfile(filename, branch, source_urls.get(filename), local_path,
                                   file_downloader=file_downloader)
                actual_sha512 = sha512_file(local_path)
                if actual_sha512 != expected_sha512:
                    raise SourceArchiveError(
                        f"SHA-512 mismatch for {pkg.origin}/{filename}: expected {expected_sha512}, got {actual_sha512}"
                    )
                manifest_lines.append(f"  {expected_sha512}  {filename}")
            manifest_lines.append("")
        (stage / "MANIFEST.txt").write_text("\n".join(manifest_lines), encoding="utf-8")

        archive = output_dir / ARCHIVE_NAME
        write_deterministic_tar_gz(stage, archive)
        checksum = output_dir / ARCHIVE_SHA256_NAME
        checksum.write_text(f"{sha256_file(archive)}  {ARCHIVE_NAME}\n", encoding="ascii")
        return archive, checksum


def main():
    parser = argparse.ArgumentParser(description="Package verified Alpine copyleft sources for a container image.")
    parser.add_argument("--image-id", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    archive, checksum = package_alpine_sources(args.image_id, args.output_dir)
    print(f"{archive} ({archive.stat().st_size} bytes)")
    print(checksum.read_text(encoding="ascii"), end="")


if __name__ == "__main__":
    main()
