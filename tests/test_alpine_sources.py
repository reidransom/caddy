import hashlib
import io
import tarfile
import tempfile
import unittest
from pathlib import Path

import alpine_sources


def make_aports_tar(repo, origin, files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, data in files.items():
            info = tarfile.TarInfo(name=f"aports-deadbeef-{repo}-{origin}/{repo}/{origin}/{name}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class AlpineSourcesTests(unittest.TestCase):
    def test_parse_apk_db_selects_only_copyleft_origins(self):
        db = (
            "P:musl\nV:1.2.5-r23\no:musl\nL:MIT\nc:" + "1" * 40 + "\n\n"
            "P:busybox\nV:1.37.0-r30\no:busybox\nL:GPL-2.0-only\nc:" + "a" * 40 + "\n\n"
            "P:busybox-binsh\nV:1.37.0-r30\no:busybox\nL:GPL-2.0-only\nc:" + "a" * 40 + "\n\n"
            "P:ca-certificates\nV:20260413-r0\no:ca-certificates\nL:MPL-2.0 AND MIT\nc:" + "b" * 40 + "\n"
        )
        pkgs = alpine_sources.parse_apk_db(db)
        self.assertEqual([p.origin for p in pkgs], ["busybox", "ca-certificates"])

    def test_parse_apkbuild_sha512sums_and_sources(self):
        h1 = "a" * 128
        h2 = "b" * 128
        apkbuild = (
            'pkgname=busybox\n'
            'pkgver=1.37.0\n'
            'source="https://busybox.net/downloads/$pkgname-$pkgver.tar.bz2\n'
            '\tcustom.patch"\n'
            f'sha512sums="\n{h1}  busybox-1.37.0.tar.bz2\n{h2}  custom.patch\n"\n'
        )
        self.assertEqual(
            alpine_sources.parse_apkbuild_sha512sums(apkbuild),
            {"busybox-1.37.0.tar.bz2": h1, "custom.patch": h2},
        )
        self.assertEqual(
            alpine_sources.parse_apkbuild_sources(apkbuild),
            {"busybox-1.37.0.tar.bz2": "https://busybox.net/downloads/busybox-1.37.0.tar.bz2"},
        )

    def test_package_alpine_sources_verifies_sha512_and_builds_archive(self):
        patch_bytes = b"--- a/foo\n+++ b/foo\n"
        tarball_bytes = b"upstream tarball payload"
        patch_sha512 = hashlib.sha512(patch_bytes).hexdigest()
        tarball_sha512 = hashlib.sha512(tarball_bytes).hexdigest()
        commit = "c" * 40
        apkbuild = (
            'pkgname=busybox\n'
            'pkgver=1.37.0\n'
            'source="https://busybox.net/downloads/busybox-1.37.0.tar.bz2\n'
            '\tfix.patch"\n'
            f'sha512sums="\n{tarball_sha512}  busybox-1.37.0.tar.bz2\n{patch_sha512}  fix.patch\n"\n'
        ).encode()
        aports_tar = make_aports_tar("main", "busybox", {"APKBUILD": apkbuild, "fix.patch": patch_bytes})
        db = f"P:busybox\nV:1.37.0-r30\no:busybox\nL:GPL-2.0-only\nc:{commit}\n"

        def docker_runner(*args):
            if args[0] == "create":
                return "cid\n"
            if args[0] == "cp":
                dest = Path(args[-1])
                if args[-2].endswith("/etc/alpine-release"):
                    dest.write_text("3.23.4\n", encoding="utf-8")
                else:
                    dest.write_text(db, encoding="utf-8")
            return ""

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            archive, checksum = alpine_sources.package_alpine_sources(
                "sha256:" + "1" * 64,
                out,
                docker_runner=docker_runner,
                bytes_downloader=lambda url: aports_tar,
                file_downloader=lambda url, dst: dst.write_bytes(tarball_bytes),
            )
            self.assertEqual(archive.name, alpine_sources.ARCHIVE_NAME)
            self.assertEqual(checksum.read_text(encoding="ascii"),
                             f"{alpine_sources.sha256_file(archive)}  {alpine_sources.ARCHIVE_NAME}\n")
            with tarfile.open(archive, "r:gz") as tar:
                names = set(tar.getnames())
                self.assertIn("alpine-sources/MANIFEST.txt", names)
                self.assertIn("alpine-sources/busybox-1.37.0-r30/APKBUILD", names)
                self.assertIn("alpine-sources/busybox-1.37.0-r30/fix.patch", names)
                self.assertIn("alpine-sources/busybox-1.37.0-r30/busybox-1.37.0.tar.bz2", names)

            with self.assertRaisesRegex(alpine_sources.SourceArchiveError, "SHA-512 mismatch"):
                alpine_sources.package_alpine_sources(
                    "sha256:" + "1" * 64,
                    out,
                    docker_runner=docker_runner,
                    bytes_downloader=lambda url: aports_tar,
                    file_downloader=lambda url, dst: dst.write_bytes(b"corrupted"),
                )
