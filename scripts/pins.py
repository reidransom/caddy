import re
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "Dockerfile"
DIGEST = r"sha256:[0-9a-f]{64}"
CADDY_RELEASE = r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}"
GO_VERSION = rf"v{CADDY_RELEASE}(?:-[0-9A-Za-z.-]+)?(?:\+incompatible)?"
PLATFORMS = ("linux/amd64", "linux/arm64")
DIGITALOCEAN_BACKEND = "github.com/libdns/digitalocean"
DIGITALOCEAN_ADAPTER = "caddy-dns.local/digitalocean"


@dataclass(frozen=True)
class Pins:
    caddy: str
    builder_digest: str
    runtime_digest: str
    digitalocean: str
    cloudflare: str


def load_pins(path=DOCKERFILE):
    source = path.read_text()

    def match(pattern):
        found = re.findall(pattern, source, flags=re.MULTILINE)
        if len(found) != 1:
            raise ValueError(f"{path}: expected exactly one match for {pattern}")
        return found[0]

    builder, builder_digest = match(rf"^FROM --platform=\$BUILDPLATFORM caddy:({CADDY_RELEASE})-builder@({DIGEST}) AS builder$")
    runtime, runtime_digest = match(rf"^FROM caddy:({CADDY_RELEASE})@({DIGEST})$")
    caddy = match(rf"^RUN xcaddy build (v{CADDY_RELEASE}) \\$")
    if caddy[1:] != builder or builder != runtime:
        raise ValueError(f"{path}: xcaddy target and upstream image versions must match")
    digitalocean = match(rf"^[ \t]+--with {re.escape(DIGITALOCEAN_BACKEND)}@({GO_VERSION}) \\$")
    cloudflare = match(rf"^[ \t]+--with github\.com/caddy-dns/cloudflare@({GO_VERSION})$")
    return Pins(caddy, builder_digest, runtime_digest, digitalocean, cloudflare)
