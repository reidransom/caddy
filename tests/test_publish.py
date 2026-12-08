import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

import publish
from pins import ModulePin, Pins

PINS = Pins(
    'v2.11.2',
    'sha256:' + '1' * 64,
    'sha256:' + '2' * 64,
    (
        ModulePin('github.com/libdns/digitalocean', version='v0.0.1'),
        ModulePin('caddy-dns.local/digitalocean', replacement='/src/digitalocean'),
        ModulePin('github.com/caddy-dns/cloudflare', version='v0.2.4'),
    ),
)
TAG = 'v2.11.2-r1'
REPO = 'localhost:5000/caddy-dns'
GHCR_REPO = 'ghcr.io/example/caddy-dns'
IMAGE = 'sha256:' + 'a' * 64
DIGEST = 'sha256:' + 'b' * 64


class ManifestResponse(io.BytesIO):
    def __init__(self, status=200, digest=DIGEST):
        super().__init__()
        self.status = status
        self.headers = {'Docker-Content-Digest': digest}


def registry_error(status, codes=()):
    body = {'errors': [{'code': code} for code in codes]}
    return HTTPError(f'http://{REPO}/v2/manifests/{TAG}', status, '', {}, io.BytesIO(json.dumps(body).encode()))


class ReleaseTagTests(unittest.TestCase):
    def test_noncanonical_or_nonpositive_tags_are_rejected(self):
        for tag in ('latest', '2.11.2-r1', 'v2.11.2', 'v2.11.2-rc.1-r1', 'v02.11.2-r1', 'v2.11.2-r0',
                    'v2.11.2-r01', 'v2.11.2-r-1', 'v2.11.2-r１', 'v2.11.2-r1\n', 'v2.11.2-r' + '1' * 120):
            with self.subTest(tag=tag), self.assertRaisesRegex(publish.ReleaseError, 'positive revision'):
                publish.validate_tag(tag, PINS)

    def test_well_formed_tag_must_match_pin(self):
        with self.assertRaisesRegex(publish.ReleaseError, 'does not match Caddy pin'):
            publish.validate_tag('v2.11.1-r2', PINS)

    def test_floating_tags_derive_minor_major_and_latest(self):
        self.assertEqual(publish.floating_tags('v2.11.2'), ('2.11', '2', 'latest'))
        self.assertEqual(publish.floating_tags('v3.0.1'), ('3.0', '3', 'latest'))
        for invalid in ('2.11.2', 'v2.11', 'v2.11.2-r1', 'latest'):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(publish.ReleaseError, 'floating tags'):
                publish.floating_tags(invalid)

    def test_http_fixture_mode_cannot_target_production(self):
        with self.assertRaisesRegex(publish.ReleaseError, 'loopback registry'):
            publish.validate_registry(GHCR_REPO, local_http=True)

    def test_public_path_refuses_internal_registry_and_vice_versa(self):
        internal = 'internal.example.test/team/caddy-dns'
        with self.assertRaisesRegex(publish.ReleaseError, 'GHCR_REPOSITORY'):
            publish.validate_registry(internal, local_http=False)
        with self.assertRaisesRegex(publish.ReleaseError, 'INTERNAL_REGISTRY_REPO'):
            publish.validate_registry(GHCR_REPO, local_http=False, internal=True)
        publish.validate_registry(internal, local_http=False, internal=True)

    def test_mutable_local_image_tag_is_not_accepted_for_publication(self):
        args = SimpleNamespace(image_id='caddy-dns:latest')
        with self.assertRaisesRegex(publish.ReleaseError, 'immutable SHA-256 image ID'):
            publish.publish(args, PINS)


class RegistryGuardTests(unittest.TestCase):
    def test_anonymous_404_with_registry_missing_code_allows_new_tag(self):
        for code in ('MANIFEST_UNKNOWN', 'NAME_UNKNOWN'):
            with self.subTest(code=code), patch('publish.open_request', side_effect=registry_error(404, (code,))):
                publish.require_absent(REPO, TAG, local_http=True)

    def test_ghcr_checks_tag_absence_with_a_scoped_bearer_token(self):
        replies = [io.BytesIO(b'{"token": "scoped-test-token"}'), registry_error(404, ('MANIFEST_UNKNOWN',))]
        with patch('publish.open_request', side_effect=replies) as request:
            authorization = publish.registry_authorization(GHCR_REPO, 'operator', 'test-password')
            publish.require_absent(GHCR_REPO, TAG, local_http=False, authorization=authorization)
        token_request, manifest_request = (call.args[0] for call in request.call_args_list)
        self.assertEqual(token_request.full_url,
                         'https://ghcr.io/token?service=ghcr.io&scope=repository%3Aexample%2Fcaddy-dns%3Apull%2Cpush')
        self.assertTrue(token_request.get_header('Authorization').startswith('Basic '))
        self.assertEqual(manifest_request.get_header('Authorization'), 'Bearer scoped-test-token')
        self.assertEqual(manifest_request.full_url, f'https://ghcr.io/v2/example/caddy-dns/manifests/{TAG}')

    def test_only_recognized_absence_allows_a_push(self):
        for status, codes in ((401, ('UNAUTHORIZED',)), (403, ('DENIED',)), (404, ()),
                              (404, ('DENIED',)), (404, ('MANIFEST_UNKNOWN', 'DENIED')),
                              (429, ('TOOMANYREQUESTS',)), (500, ('MANIFEST_UNKNOWN',))):
            with self.subTest(status=status, codes=codes), patch('publish.open_request', side_effect=registry_error(status, codes)):
                with self.assertRaisesRegex(publish.ReleaseError, 'cannot confirm .* is absent'):
                    publish.require_absent(REPO, TAG, local_http=True)
        with patch('publish.open_request', side_effect=HTTPError('', 404, '', {}, io.BytesIO(b'not a registry response'))):
            with self.assertRaisesRegex(publish.ReleaseError, 'cannot confirm .* is absent'):
                publish.require_absent(REPO, TAG, local_http=True)

    def test_existing_tag_aborts_before_any_push(self):
        with tempfile.TemporaryDirectory() as directory:
            notes = Path(directory) / 'notes'
            args = SimpleNamespace(tag=TAG, repo=REPO, local_http=True, image_id=IMAGE, notes_file=notes)
            with (patch('publish.package_binary'), patch('publish.package_alpine_sources', return_value=()),
                  patch('publish.open_request', return_value=ManifestResponse()),
                  patch('publish.docker') as docker):
                docker.side_effect = lambda *args, **kwargs: args[3] if "--platform" in args else IMAGE
                with self.assertRaisesRegex(publish.ReleaseError, 'refusing to overwrite existing registry tag'):
                    publish.publish(args, PINS)
                self.assertFalse(any(call.args[0] == 'push' for call in docker.call_args_list))
                self.assertFalse(notes.exists())

    def test_invalid_digest_after_push_does_not_resolve_to_a_pull_ref(self):
        for digest in ('', 'sha256:abcd', 'sha512:' + '0' * 64):
            with self.subTest(digest=digest), patch('publish.open_request', return_value=ManifestResponse(digest=digest)):
                with self.assertRaisesRegex(publish.ReleaseError, 'did not resolve .* to a SHA-256 digest'):
                    publish.resolve_digest(REPO, TAG, local_http=True)

    def test_different_pulled_id_or_platform_cannot_produce_release_notes(self):
        for actual in (DIGEST, "linux/amd64"):
            with self.subTest(actual=actual), tempfile.TemporaryDirectory() as directory:
                notes = Path(directory) / 'notes'
                args = SimpleNamespace(tag=TAG, repo=REPO, local_http=True, image_id=IMAGE, notes_file=notes)

                def docker_result(*command, **kwargs):
                    if "--platform" in command:
                        platform = command[3]
                        if actual == "linux/amd64" and command[-1] != IMAGE and platform == "linux/arm64":
                            return actual
                        return platform
                    if command[:2] == ('image', 'inspect'):
                        return DIGEST if actual == DIGEST and command[-1] != IMAGE else IMAGE

                responses = [registry_error(404, ('MANIFEST_UNKNOWN',)), ManifestResponse()]
                with (patch('publish.package_binary'), patch('publish.package_alpine_sources', return_value=()),
                      patch('publish.open_request', side_effect=responses),
                      patch('publish.docker', side_effect=docker_result) as docker):
                    with self.assertRaisesRegex(publish.ReleaseError, 'resolved to .* expected'):
                        publish.publish(args, PINS)
                self.assertEqual([call.args[1] for call in docker.call_args_list if call.args[0] == 'push'],
                                 [f'{REPO}:{TAG}'])
                self.assertFalse(notes.exists())

    def test_verified_publish_pushes_floating_tags_and_checks_their_digests(self):
        with tempfile.TemporaryDirectory() as directory:
            notes = Path(directory) / 'notes'
            args = SimpleNamespace(tag=TAG, repo=REPO, local_http=True, image_id=IMAGE, notes_file=notes)

            def docker_result(*command, **kwargs):
                if "--platform" in command:
                    return command[3]
                if command[:2] == ('image', 'inspect'):
                    return IMAGE

            responses = [
                registry_error(404, ('MANIFEST_UNKNOWN',)),
                ManifestResponse(digest=DIGEST),
                ManifestResponse(digest=DIGEST),
                ManifestResponse(digest=DIGEST),
                ManifestResponse(digest=DIGEST),
            ]
            with (contextlib.redirect_stdout(io.StringIO()),
                  patch('publish.package_binary', return_value=()),
                  patch('publish.package_alpine_sources', return_value=()),
                  patch('publish.open_request', side_effect=responses) as request,
                  patch('publish.docker', side_effect=docker_result) as docker):
                publish.publish(args, PINS)
            self.assertEqual([call.args[1] for call in docker.call_args_list if call.args[0] == 'push'],
                             [f'{REPO}:{TAG}', f'{REPO}:2.11', f'{REPO}:2', f'{REPO}:latest'])
            self.assertEqual([call.args[0].full_url.rsplit('/', 1)[-1] for call in request.call_args_list],
                             [TAG, TAG, '2.11', '2', 'latest'])
            rendered = notes.read_text(encoding='utf-8')
            self.assertIn(f'docker pull {REPO}@{DIGEST}', rendered)
            for alias in ('2.11', '2', 'latest'):
                self.assertIn(f'`{REPO}:{alias}`', rendered)

    def test_mismatched_floating_tag_digest_aborts_before_writing_notes(self):
        with tempfile.TemporaryDirectory() as directory:
            notes = Path(directory) / 'notes'
            args = SimpleNamespace(tag=TAG, repo=REPO, local_http=True, image_id=IMAGE, notes_file=notes)

            def docker_result(*command, **kwargs):
                if "--platform" in command:
                    return command[3]
                if command[:2] == ('image', 'inspect'):
                    return IMAGE

            responses = [
                registry_error(404, ('MANIFEST_UNKNOWN',)),
                ManifestResponse(digest=DIGEST),
                ManifestResponse(digest='sha256:' + 'c' * 64),
            ]
            with (patch('publish.package_binary', return_value=()),
                  patch('publish.package_alpine_sources', return_value=()),
                  patch('publish.open_request', side_effect=responses),
                  patch('publish.docker', side_effect=docker_result)):
                with self.assertRaisesRegex(publish.ReleaseError, f'{REPO}:2\\.11 resolved to .* expected {DIGEST}'):
                    publish.publish(args, PINS)
            self.assertFalse(notes.exists())


class NativeAssetTests(unittest.TestCase):
    def test_packages_notice_from_the_binary_container_and_rejects_empty_notice(self):
        for contents in (b'License inventory for caddy-linux-arm64\n', b''):
            with self.subTest(contents=contents), tempfile.TemporaryDirectory() as directory:
                def docker(command, *args, **_):
                    if command == 'create':
                        self.assertEqual(args, ('--pull=never', '--platform', 'linux/arm64', IMAGE))
                        return 'container\n'
                    if command == 'rm':
                        self.assertEqual(args, ('--volumes', 'container'))
                        return
                    self.assertEqual(command, 'cp')
                    sources = {'container:/usr/bin/caddy': b'ELF fixture',
                               'container:/usr/share/licenses/caddy-dns/THIRD_PARTY_NOTICES': contents}
                    Path(args[-1]).write_bytes(sources[args[-2]])

                with (patch('publish.docker', side_effect=docker) as run,
                      patch('publish.subprocess.check_output', return_value='  Machine: AArch64\n')):
                    if contents:
                        binary, checksum, notice = publish.package_binary(IMAGE, Path(directory), 'linux/arm64')
                        self.assertEqual(notice.read_bytes(), contents)
                        self.assertEqual(notice.name, f'{binary.name}.NOTICES')
                        self.assertEqual(checksum.read_text().split()[-1], binary.name)
                    else:
                        with self.assertRaisesRegex(publish.ReleaseError, 'arm64\\.NOTICES is empty'):
                            publish.package_binary(IMAGE, Path(directory), 'linux/arm64')
                    self.assertEqual(run.call_args.args, ('rm', '--volumes', 'container'))

    def test_release_only_goes_public_after_notice_upload(self):
        for upload_status in (201, 413):
            with self.subTest(upload_status=upload_status), tempfile.TemporaryDirectory() as directory:
                binary = Path(directory) / 'caddy-linux-arm64'
                checksum = binary.with_suffix('.sha256')
                notice = binary.with_suffix('.NOTICES')
                assets = (binary, checksum, notice)
                files = {binary.name: b'ELF fixture', checksum.name: b'checksum fixture', notice.name: b'notice fixture'}
                for asset in assets:
                    asset.write_bytes(files[asset.name])
                release = publish.ForgejoRelease.__new__(publish.ForgejoRelease)
                release.url = 'https://forge.example/api/v1/repos/owner/repo'
                release.tag, release.commit, release.token = TAG, 'commit', 'fixture'
                uploaded = {}
                published = False

                def serve(request, **_):
                    nonlocal published
                    endpoint = request.full_url.removeprefix(release.url)
                    if endpoint == '/releases':
                        self.assertTrue(json.loads(request.data)['draft'])
                        response = io.BytesIO(b'{"id": 42}')
                        response.status = 201
                    elif endpoint.startswith('/releases/42/assets?name='):
                        name = endpoint.split('=', 1)[1]
                        uploaded[name] = request.data.read()
                        self.assertEqual(int(request.get_header('Content-length')), len(uploaded[name]))
                        response = io.BytesIO()
                        response.status = upload_status if name == notice.name else 201
                    else:
                        self.assertEqual(endpoint, '/releases/42')
                        self.assertEqual(request.get_method(), 'PATCH')
                        self.assertEqual(json.loads(request.data), {'draft': False})
                        self.assertEqual(uploaded, files)
                        published = True
                        response = io.BytesIO()
                        response.status = 200
                    return response

                with patch('publish.open_request', side_effect=serve):
                    if upload_status == 201:
                        release.create('notes', assets)
                        self.assertTrue(published)
                    else:
                        with self.assertRaisesRegex(publish.ReleaseError, 'uploading .* returned HTTP 413'):
                            release.create('notes', assets)
                        self.assertFalse(published)
