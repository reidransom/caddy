import hashlib
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request
from unittest.mock import patch

from github_release import API, HTTPSRedirect, ReleaseError, from_forgejo, publish_github, require_github_tag
from pins import ModulePin, Pins

TAG = 'v2.11.2-r1'
COMMIT = 'a' * 40
TAG_ID = 'b' * 40
NOTES = 'Verified release notes\n'
GHCR = 'ghcr.io/example/caddy-dns'
REF = f'{GHCR}@sha256:' + 'c' * 64
UPLOAD_URL = 'https://uploads.github.com/repos/example/caddy-dns'


def digest(data):
    return hashlib.sha256(data).hexdigest()


def http_error(code):
    return HTTPError('https://api.github.com/', code, 'fixture', {}, None)


class GitHub:
    def __init__(self):
        self.commit = COMMIT
        self.release = None
        self.uploads = []
        self.upload_failure = None
        self.writes = []

    def request(self, path, payload=None, *, method=None, asset=None, upload_url=None):
        if path == f'/git/ref/tags/{TAG}':
            return {'object': {'type': 'tag', 'sha': TAG_ID}}
        if path == f'/git/tags/{TAG_ID}':
            return {'object': {'type': 'commit', 'sha': self.commit}}
        if path == '/releases?per_page=100&page=1':
            return [] if self.release is None else [self.release]
        self.writes.append((method, path))
        if path == '/releases':
            self.release = {'id': 1, 'assets': [], 'prerelease': False,
                            'html_url': f'https://github.com/example/caddy-dns/releases/tag/{TAG}', **payload}
            return self.release
        if method == 'DELETE':
            self.release['assets'] = [a for a in self.release['assets'] if path != f"/releases/assets/{a['id']}"]
            return None
        if method == 'PATCH':
            self.release.update(payload)
            return self.release
        if asset is not None and upload_url == UPLOAD_URL and path == f'/releases/1/assets?name={asset.name}':
            assert self.release['draft'], 'uploaded to a published release'
            self.uploads.append(asset.name)
            stored = {'id': len(self.uploads), 'name': asset.name, 'state': 'uploaded',
                      'digest': f'sha256:{digest(asset.read_bytes())}', 'size': asset.stat().st_size}
            if asset.name == self.upload_failure:
                self.release['assets'].append({**stored, 'state': 'starter', 'size': 0, 'digest': None})
                raise http_error(502)
            self.release['assets'].append(stored)
            return stored
        raise AssertionError(f'unexpected request: {method} {path}')


class GitHubReleaseTests(unittest.TestCase):
    def setUp(self):
        self.api = GitHub()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.digests = {}
        for name in ('caddy-linux-amd64', 'caddy-linux-arm64'):
            data = name.encode()
            self.write(name, data)
            self.write(f'{name}.sha256', f'{digest(data)}  {name}\n'.encode())
            self.write(f'{name}.NOTICES', f'License inventory for {name}\n'.encode())

    def write(self, name, data):
        (self.directory / name).write_bytes(data)
        self.digests[name] = digest(data)

    def publish(self):
        return publish_github(self.api, UPLOAD_URL, TAG, COMMIT, NOTES, self.directory, self.digests)

    def test_wrong_annotated_tag_commit_cannot_create_release(self):
        self.api.commit = 'f' * 40
        with self.assertRaisesRegex(ReleaseError, 'does not match'):
            self.publish()
        self.assertEqual(self.api.writes, [])

    def test_missing_tag_times_out_without_writing(self):
        with patch.object(self.api, 'request', side_effect=http_error(404)) as request:
            with self.assertRaisesRegex(ReleaseError, 'did not arrive'):
                require_github_tag(self.api, TAG, COMMIT, timeout=0)
        request.assert_called_once_with(f'/git/ref/tags/{TAG}')

    def test_failed_upload_remains_draft_and_retry_preserves_completed_assets(self):
        failure = 'caddy-linux-arm64'
        self.api.upload_failure = failure
        with self.assertRaises(HTTPError) as failure_response:
            self.publish()
        failure_response.exception.close()
        self.assertTrue(self.api.release['draft'])
        self.assertNotIn(('PATCH', '/releases/1'), self.api.writes)

        self.api.upload_failure = None
        self.publish()
        self.assertFalse(self.api.release['draft'])
        self.assertEqual(self.api.uploads.count('caddy-linux-amd64'), 1)
        self.assertEqual(self.api.uploads.count(failure), 2)
        self.assertEqual({a['name']: a['digest'] for a in self.api.release['assets']},
                         {name: f'sha256:{hash_}' for name, hash_ in self.digests.items()})

        self.api.writes.clear()
        self.assertTrue(self.publish().endswith(TAG))
        self.assertEqual(self.api.writes, [])

    def test_conflicting_published_asset_cannot_be_replaced(self):
        self.publish()
        self.api.release['assets'][0]['digest'] = 'sha256:' + '0' * 64
        self.api.writes.clear()
        with self.assertRaisesRegex(ReleaseError, 'differs from the verified Forgejo asset'):
            self.publish()
        self.assertEqual(self.api.writes, [])

    def test_conflicting_draft_notes_are_not_changed(self):
        self.api.upload_failure = 'caddy-linux-amd64'
        with self.assertRaises(HTTPError) as failure_response:
            self.publish()
        failure_response.exception.close()
        self.api.release['body'] = 'not the verified release'
        self.api.writes.clear()
        with self.assertRaisesRegex(ReleaseError, 'conflicting metadata'):
            self.publish()
        self.assertEqual(self.api.writes, [])


class ForgejoSourceTests(unittest.TestCase):
    def test_copies_only_checked_assets_and_regenerates_public_notes(self):
        pins = Pins(
            'v2.11.2',
            '',
            '',
            (
                ModulePin('github.com/libdns/digitalocean', version='v0.0.1'),
                ModulePin('caddy-dns.local/digitalocean', replacement='/src/digitalocean'),
                ModulePin('github.com/caddy-dns/cloudflare', version='v0.2.4'),
            ),
        )
        for corrupt in (None, 'binary', 'notice', 'alpine_sources'):
            with self.subTest(corrupt=corrupt), tempfile.TemporaryDirectory() as work:
                root = Path(work) / 'checkout'
                root.mkdir()
                (root / 'LICENSE').write_bytes(b'reviewed license')
                (root / 'NOTICE').write_bytes(b'reviewed notice')
                payloads = {
                    'LICENSE': (root / 'LICENSE').read_bytes(),
                    'NOTICE': (root / 'NOTICE').read_bytes(),
                    'alpine-sources.tar.gz': b'alpine sources archive',
                    'private.txt': b'not for publication',
                }
                payloads['alpine-sources.tar.gz.sha256'] = (
                    f"{digest(payloads['alpine-sources.tar.gz'])}  alpine-sources.tar.gz\n".encode()
                )
                for name in ('caddy-linux-amd64', 'caddy-linux-arm64'):
                    payloads[name] = name.encode()
                    payloads[f'{name}.sha256'] = f'{digest(payloads[name])}  {name}\n'.encode()
                    payloads[f'{name}.NOTICES'] = f'License inventory for {name}\n'.encode()
                if corrupt == 'binary':
                    payloads['caddy-linux-arm64'] += b'corrupted'
                elif corrupt == 'notice':
                    payloads['caddy-linux-arm64.NOTICES'] = b''
                elif corrupt == 'alpine_sources':
                    payloads['alpine-sources.tar.gz'] += b'corrupted'

                def response(path):
                    if path == f'/tags/{TAG}':
                        return {'id': TAG_ID, 'commit': {'sha': COMMIT}}
                    if path == f'/releases/tags/{TAG}':
                        return {'draft': False, 'tag_name': TAG, 'body': f'docker pull {REF}\n\n(private operator notes)',
                                'assets': [{'name': name, 'type': 'attachment', 'size': len(data),
                                            'browser_download_url': f'https://forge.example/{name}'}
                                           for name, data in payloads.items()]}
                    raise AssertionError(path)

                def download(url, *, destination):
                    data = payloads[url.rsplit('/', 1)[-1]]
                    destination.write_bytes(data)
                    return digest(data)

                api = API('https://forge.example/api/v1/repos/example/caddy-dns', 'fixture')
                with patch('github_release.ROOT', root), patch.object(api, 'request', side_effect=response), \
                     patch.object(api, 'download', side_effect=download):
                    if corrupt == 'binary':
                        with self.assertRaisesRegex(ReleaseError, 'checksum mismatch.*arm64'):
                            from_forgejo(api, TAG, COMMIT, TAG_ID, GHCR, pins, Path(work))
                    elif corrupt == 'notice':
                        with self.assertRaisesRegex(ReleaseError, 'arm64\\.NOTICES is empty'):
                            from_forgejo(api, TAG, COMMIT, TAG_ID, GHCR, pins, Path(work))
                    elif corrupt == 'alpine_sources':
                        with self.assertRaisesRegex(ReleaseError, 'checksum mismatch.*alpine-sources'):
                            from_forgejo(api, TAG, COMMIT, TAG_ID, GHCR, pins, Path(work))
                    else:
                        notes, assets = from_forgejo(api, TAG, COMMIT, TAG_ID, GHCR, pins, Path(work))
                        self.assertIn(REF, notes)
                        self.assertIn(f'`{GHCR}:2.11`, `{GHCR}:2`, `{GHCR}:latest`', notes)
                        self.assertIn('matching `.sha256` and `.NOTICES` files', notes)
                        self.assertIn('- `github.com/libdns/digitalocean`: `v0.0.1`', notes)
                        self.assertIn('- `github.com/caddy-dns/cloudflare`: `v0.2.4`', notes)
                        self.assertNotIn('private operator notes', notes)
                        self.assertEqual(assets, {n: digest(data) for n, data in payloads.items() if n != 'private.txt'})
                        self.assertFalse((Path(work) / 'private.txt').exists())
                        github = GitHub()
                        publish_github(github, UPLOAD_URL, TAG, COMMIT, notes, Path(work), assets)
                        self.assertFalse(github.release['draft'])
                        self.assertEqual({a['name']: a['digest'] for a in github.release['assets']},
                                         {n: f'sha256:{digest(data)}' for n, data in payloads.items()
                                          if n != 'private.txt'})
                        # Also verify dereferenced local tag ref (as left by actions/checkout) matches annotated Forgejo tag
                        notes2, assets2 = from_forgejo(api, TAG, COMMIT, COMMIT, GHCR, pins, Path(work))
                        self.assertEqual((notes2, assets2), (notes, assets))
                        # Verify --assets-dir reads verified local bytes after checking Forgejo metadata
                        local_dir = Path(work) / 'local-assets'
                        local_dir.mkdir()
                        for n, data in payloads.items():
                            if n != 'private.txt':
                                (local_dir / n).write_bytes(data)
                        work2 = Path(work) / 'out2'
                        work2.mkdir()
                        notes3, assets3 = from_forgejo(api, TAG, COMMIT, COMMIT, GHCR, pins, work2, local_assets_dir=local_dir)
                        self.assertEqual((notes3, assets3), (notes, assets))
                        with self.assertRaisesRegex(ReleaseError, 'does not match'):
                            from_forgejo(api, TAG, 'f' * 40, 'f' * 40, GHCR, pins, Path(work))

    def test_attachment_origin_and_redirect_do_not_disclose_token(self):
        api = API('https://forge.example/api/v1/repos/example/caddy-dns', 'token placeholder')
        with self.assertRaisesRegex(ReleaseError, 'outside the source origin'):
            api.download('https://external.example/elsewhere')
        request = Request('https://forge.example/attachments/example')
        request.add_unredirected_header('Authorization', 'token placeholder')
        handler = HTTPSRedirect()
        safe = handler.redirect_request(request, None, 302, '', {}, 'https://storage.example/signed')
        self.assertFalse(safe.has_header('Authorization'))
        with self.assertRaisesRegex(ReleaseError, 'must use HTTPS'):
            handler.redirect_request(request, None, 302, '', {}, 'http://storage.example/signed')
