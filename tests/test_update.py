import hashlib
import json
import tempfile
import threading
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from pins import DOCKERFILE, MODULES_FILE, ModulePin, load_modules, load_pins
from update import CADDY_MODULE, Upstream, plan

CADDY = "v2.11.2"
DIGITALOCEAN_MODULE = "github.com/libdns/digitalocean"
CLOUDFLARE_MODULE = "github.com/caddy-dns/cloudflare"
ROUTE53_MODULE = "github.com/caddy-dns/route53"
DIGITALOCEAN = "v0.0.0-20250606071607-dfa7af5c2e31"
CLOUDFLARE = "v0.2.4"
ROUTE53 = "v1.6.0"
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


class ModuleConfigTest(unittest.TestCase):
    def test_load_modules_supports_comments_blank_lines_and_custom_providers(self):
        with tempfile.TemporaryDirectory() as tempdir:
            modules_file = Path(tempdir) / "modules.txt"
            modules_file.write_text(
                "# Custom DNS providers\n"
                "\n"
                f"  {ROUTE53_MODULE}@{ROUTE53}  # AWS Route 53\n"
                f"{CLOUDFLARE_MODULE}@{CLOUDFLARE}\n"
                "caddy-dns.local/custom=/src/custom\n",
                encoding="utf-8",
            )
            self.assertEqual(
                load_modules(modules_file),
                (
                    ModulePin(ROUTE53_MODULE, version=ROUTE53),
                    ModulePin(CLOUDFLARE_MODULE, version=CLOUDFLARE),
                    ModulePin("caddy-dns.local/custom", replacement="/src/custom"),
                ),
            )

    def test_load_modules_rejects_unpinned_or_duplicate_entries(self):
        invalid_cases = (
            ("unpinned", f"{ROUTE53_MODULE}\n"),
            ("floating latest", f"{ROUTE53_MODULE}@latest\n"),
            ("whitespace", f"{ROUTE53_MODULE} @{ROUTE53}\n"),
            ("duplicate", f"{CLOUDFLARE_MODULE}@{CLOUDFLARE}\n{CLOUDFLARE_MODULE}@v0.2.5\n"),
            ("path traversal", "caddy-dns.local/bad=/src/../etc\n"),
        )
        for label, contents in invalid_cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tempdir:
                modules_file = Path(tempdir) / "modules.txt"
                modules_file.write_text(contents, encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_modules(modules_file)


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
        self.metadata(DIGITALOCEAN_MODULE, DIGITALOCEAN)
        self.metadata(CLOUDFLARE_MODULE, CLOUDFLARE)
        builder = self.manifest("2.11.2-builder", "a")
        runtime = self.manifest("2.11.2", "b")
        self.source = (
            f"FROM --platform=$BUILDPLATFORM caddy:2.11.2-builder@{builder} AS builder\n"
            f'RUN set -euf; \\\n    xcaddy build {CADDY} "$@"\n\n'
            f"FROM caddy:2.11.2@{runtime}\n"
            "COPY --from=builder /usr/bin/caddy /usr/bin/caddy\n"
        )
        self.modules_source = (
            "# Pinned modules\n"
            f"{DIGITALOCEAN_MODULE}@{DIGITALOCEAN}\n"
            "caddy-dns.local/digitalocean=/src/digitalocean\n"
            f"{CLOUDFLARE_MODULE}@{CLOUDFLARE} # Cloudflare DNS\n"
        )
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        self.dockerfile = Path(tempdir.name) / "Dockerfile"
        self.modules_file = Path(tempdir.name) / "modules.txt"
        self.dockerfile.write_text(self.source, encoding="utf-8")
        self.modules_file.write_text(self.modules_source, encoding="utf-8")
        self.pins = load_pins(self.dockerfile, self.modules_file)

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
        if proposal.target == DOCKERFILE:
            target = self.dockerfile.with_name("Proposed.Dockerfile")
            target.write_text(proposal.render(self.source), encoding="utf-8")
            return load_pins(target, self.modules_file)
        self.assertEqual(proposal.target, MODULES_FILE)
        target = self.modules_file.with_name("Proposed.modules.txt")
        rendered = proposal.render(self.modules_source)
        target.write_text(rendered, encoding="utf-8")
        return load_pins(self.dockerfile, target)

    def replace_module(self, module, version):
        return replace(
            self.pins,
            modules=tuple(
                replace(pin, version=version) if pin.module == module else pin
                for pin in self.pins.modules
            ),
        )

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
        for module, old, new in ((DIGITALOCEAN_MODULE, DIGITALOCEAN, pseudo), (CLOUDFLARE_MODULE, CLOUDFLARE, "v0.2.5")):
            self.metadata(module, new, NEWER_COMMIT)
            self.metadata(module, old, ref=f"@v/{old}.info")

        proposals = {proposal.kind: proposal for proposal in plan(self.pins, self.upstream)}

        self.assertEqual(set(proposals), {"digitalocean", "cloudflare"})
        self.assertEqual(self.proposed_pins(proposals["digitalocean"]), self.replace_module(DIGITALOCEAN_MODULE, pseudo))
        self.assertEqual(self.proposed_pins(proposals["cloudflare"]), self.replace_module(CLOUDFLARE_MODULE, "v0.2.5"))
        self.assertIn("# Cloudflare DNS", proposals["cloudflare"].render(self.modules_source))

    def test_arbitrary_custom_provider_in_modules_file_gets_proposed(self):
        self.modules_source = f"{ROUTE53_MODULE}@{ROUTE53}\n"
        self.modules_file.write_text(self.modules_source, encoding="utf-8")
        self.pins = load_pins(self.dockerfile, self.modules_file)
        self.metadata(ROUTE53_MODULE, "v1.7.0", NEWER_COMMIT)
        self.metadata(ROUTE53_MODULE, ROUTE53, ref=f"@v/{ROUTE53}.info")

        proposal, = plan(self.pins, self.upstream)

        self.assertEqual(proposal.kind, "route53")
        self.assertEqual(self.proposed_pins(proposal), self.replace_module(ROUTE53_MODULE, "v1.7.0"))

    def test_incomplete_image_pair_cannot_bump_caddy(self):
        self.metadata(CADDY_MODULE, "v2.12.0")
        self.manifest("2.12.0-builder", "c")
        self.metadata(CLOUDFLARE_MODULE, "v0.2.5", NEWER_COMMIT)
        self.metadata(CLOUDFLARE_MODULE, CLOUDFLARE, ref=f"@v/{CLOUDFLARE}.info")

        for runtime_platform in (None, ("linux", "amd64"), ("linux", "arm64"), ("windows", "amd64")):
            with self.subTest(runtime_platform=runtime_platform):
                if runtime_platform:
                    self.manifest("2.12.0", "d", (runtime_platform,))
                proposal, = plan(self.pins, self.upstream)
                self.assertEqual(self.proposed_pins(proposal), self.replace_module(CLOUDFLARE_MODULE, "v0.2.5"))

    def test_older_proxy_metadata_does_not_roll_back_modules(self):
        self.metadata(DIGITALOCEAN_MODULE, "v0.0.0-20250501000000-ed45d2867107", OLDER_COMMIT)
        self.metadata(CLOUDFLARE_MODULE, "v0.2.5", OLDER_COMMIT)
        self.metadata(CLOUDFLARE_MODULE, CLOUDFLARE, ref=f"@v/{CLOUDFLARE}.info")

        self.assertEqual(list(plan(self.pins, self.upstream)), [])
