import hashlib
import json
import tempfile
import threading
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from pins import load_pins
from update import CADDY_MODULE, MODULES, Upstream, plan

CADDY = "v2.11.2"
DIGITALOCEAN = "v0.0.0-20250606071607-dfa7af5c2e31"
CLOUDFLARE = "v0.2.4"
OLDER_COMMIT = "2025-05-01T00:00:00Z"
NEWER_COMMIT = "2025-06-12T00:00:00Z"
CURRENT_COMMIT = "2025-06-06T07:45:28Z"


class FixtureServer(BaseHTTPRequestHandler):
    def do_GET(self):
        body = self.server.routes.get(self.path)
        if body is None:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


class DependencyProposalsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureServer)
        thread = threading.Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(thread.join)
        cls.addClassCleanup(cls.server.shutdown)
        endpoint = f"http://127.0.0.1:{cls.server.server_port}"
        cls.upstream = Upstream(f"{endpoint}/go", f"{endpoint}/caddy", f"{endpoint}/auth")

    def setUp(self):
        self.server.routes = {"/auth": b'{"token":"registry-fixture"}'}
        self.metadata(CADDY_MODULE, CADDY)
        self.metadata(MODULES["digitalocean"], DIGITALOCEAN)
        self.metadata(MODULES["cloudflare"], CLOUDFLARE)
        builder = self.manifest("2.11.2-builder", "a")
        runtime = self.manifest("2.11.2", "b")
        self.source = (
            f"FROM --platform=$BUILDPLATFORM caddy:2.11.2-builder@{builder} AS builder\n"
            f"RUN xcaddy build {CADDY} \\\n"
            f"    --with {MODULES['digitalocean']}@{DIGITALOCEAN} \\\n"
            f"    --with {MODULES['cloudflare']}@{CLOUDFLARE}\n\n"
            f"FROM caddy:2.11.2@{runtime}\n"
            "COPY --from=builder /usr/bin/caddy /usr/bin/caddy\n"
        )
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        self.dockerfile = Path(tempdir.name) / "Dockerfile"
        self.dockerfile.write_text(self.source)
        self.pins = load_pins(self.dockerfile)

    def metadata(self, module, version, timestamp=CURRENT_COMMIT, *, ref="@latest"):
        self.server.routes[f"/go/{module}/{ref}"] = json.dumps({"Version": version, "Time": timestamp}).encode()

    def manifest(self, tag, image_id, platforms=(("linux", "amd64"), ("linux", "arm64"))):
        manifests = [{
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "digest": f"sha256:{image_id * 64}",
            "size": 456,
            "platform": {"os": os, "architecture": arch},
        } for os, arch in platforms]
        body = json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json",
                           "manifests": manifests}).encode()
        self.server.routes[f"/caddy/manifests/{tag}"] = body
        return "sha256:" + hashlib.sha256(body).hexdigest()

    def proposed_pins(self, proposal):
        target = self.dockerfile.with_name("Proposed.Dockerfile")
        target.write_text(proposal.render(self.source))
        return load_pins(target)

    def test_caddy_bump_pairs_both_tags_and_digests_with_xcaddy(self):
        self.metadata(CADDY_MODULE, "v2.12.0")
        builder = self.manifest("2.12.0-builder", "c")
        runtime = self.manifest("2.12.0", "d")

        proposal, = plan(self.pins, self.upstream)

        self.assertEqual(self.proposed_pins(proposal), replace(self.pins, caddy="v2.12.0",
                                                               builder_digest=builder, runtime_digest=runtime))

    def test_refresh_republished_digest_without_changing_version(self):
        runtime = self.manifest("2.11.2", "e")

        proposal, = plan(self.pins, self.upstream)

        self.assertEqual(self.proposed_pins(proposal), replace(self.pins, runtime_digest=runtime))

    def test_module_proposals_are_isolated_and_accept_pseudo_versions(self):
        pseudo = "v0.0.0-20250612000000-ec45d2867107"
        for name, old, new in (("digitalocean", DIGITALOCEAN, pseudo), ("cloudflare", CLOUDFLARE, "v0.2.5")):
            self.metadata(MODULES[name], new, NEWER_COMMIT)
            self.metadata(MODULES[name], old, ref=f"@v/{old}.info")

        proposals = {proposal.kind: proposal for proposal in plan(self.pins, self.upstream)}

        self.assertEqual(set(proposals), {"digitalocean", "cloudflare"})
        self.assertEqual(self.proposed_pins(proposals["digitalocean"]), replace(self.pins, digitalocean=pseudo))
        self.assertEqual(self.proposed_pins(proposals["cloudflare"]), replace(self.pins, cloudflare="v0.2.5"))

    def test_incomplete_image_pair_cannot_bump_caddy(self):
        self.metadata(CADDY_MODULE, "v2.12.0")
        self.manifest("2.12.0-builder", "c")
        self.metadata(MODULES["cloudflare"], "v0.2.5", NEWER_COMMIT)
        self.metadata(MODULES["cloudflare"], CLOUDFLARE, ref=f"@v/{CLOUDFLARE}.info")

        for runtime_platform in (None, ("linux", "amd64"), ("linux", "arm64"), ("windows", "amd64")):
            with self.subTest(runtime_platform=runtime_platform):
                if runtime_platform:
                    self.manifest("2.12.0", "d", (runtime_platform,))
                proposal, = plan(self.pins, self.upstream)
                self.assertEqual(self.proposed_pins(proposal), replace(self.pins, cloudflare="v0.2.5"))

    def test_older_proxy_metadata_does_not_roll_back_modules(self):
        self.metadata(MODULES["digitalocean"], "v0.0.0-20250501000000-ed45d2867107", OLDER_COMMIT)
        self.metadata(MODULES["cloudflare"], "v0.2.5", OLDER_COMMIT)
        self.metadata(MODULES["cloudflare"], CLOUDFLARE, ref=f"@v/{CLOUDFLARE}.info")

        self.assertEqual(list(plan(self.pins, self.upstream)), [])
