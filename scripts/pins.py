import re
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "Dockerfile"
MODULES_FILE = ROOT / "modules.txt"
DIGEST = r"sha256:[0-9a-f]{64}"
CADDY_RELEASE = r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}"
GO_VERSION = rf"v{CADDY_RELEASE}(?:-[0-9A-Za-z.-]+)?(?:\+incompatible)?"
GO_MODULE = r"[A-Za-z0-9._~-]+(?:/[A-Za-z0-9._~-]+)+"
PLATFORMS = ("linux/amd64", "linux/arm64")


@dataclass(frozen=True)
class ModulePin:
    module: str
    version: str

    @property
    def spec(self):
        return f"{self.module}@{self.version}"

    @property
    def label(self):
        return self.module.rsplit("/", 1)[-1]


@dataclass(frozen=True)
class Pins:
    caddy: str
    builder_digest: str
    runtime_digest: str
    modules: tuple[ModulePin, ...]


def load_modules(path=MODULES_FILE):
    modules = []
    seen = set()
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if any(ch.isspace() for ch in line):
            raise ValueError(f"{path}:{lineno}: unexpected whitespace in module spec {line!r}")
        match = re.fullmatch(rf"({GO_MODULE})@({GO_VERSION})", line)
        if not match:
            raise ValueError(f"{path}:{lineno}: expected pinned <module>@<version>, got {line!r}")
        module, version = match.groups()
        if ".." in module.split("/"):
            raise ValueError(f"{path}:{lineno}: invalid module path {module!r}")
        if module in seen:
            raise ValueError(f"{path}:{lineno}: duplicate module {module!r}")
        seen.add(module)
        modules.append(ModulePin(module=module, version=version))
    return tuple(modules)


def load_pins(path=DOCKERFILE, modules_path=None):
    source = path.read_text(encoding="utf-8")

    def match(pattern):
        found = re.findall(pattern, source, flags=re.MULTILINE)
        if len(found) != 1:
            raise ValueError(f"{path}: expected exactly one match for {pattern}")
        return found[0]

    builder, builder_digest = match(rf"^FROM --platform=\$BUILDPLATFORM caddy:({CADDY_RELEASE})-builder@({DIGEST}) AS builder$")
    runtime, runtime_digest = match(rf"^FROM caddy:({CADDY_RELEASE})@({DIGEST})$")
    caddy = match(rf'^[ \t]*xcaddy build (v{CADDY_RELEASE}) "\$@"$')
    if caddy[1:] != builder or builder != runtime:
        raise ValueError(f"{path}: xcaddy target and upstream image versions must match")
    resolved_modules = path.parent / MODULES_FILE.name if modules_path is None else modules_path
    return Pins(caddy, builder_digest, runtime_digest, load_modules(resolved_modules))
