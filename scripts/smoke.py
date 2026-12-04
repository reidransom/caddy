import argparse
import json
import subprocess
import sys

from pins import PLATFORMS, ROOT, load_pins


def smoke(image, platform):
    pins = load_pins()
    actual = subprocess.check_output(
        ["docker", "image", "inspect", "--platform", platform, "--format", "{{.Os}}/{{.Architecture}}", image],
        text=True,
    ).strip()
    if actual != platform:
        raise ValueError(f"{image}: expected {platform}, got {actual}")

    def caddy(*args, stdin=None, capture=False, check=True):
        command = [
            "docker", "run", "--rm", "--pull=never", "--platform", platform, "--network=none",
            "--entrypoint=/usr/bin/caddy",
        ]
        if stdin is not None:
            command.append("--interactive")
        return subprocess.run(
            [*command, image, *args], input=stdin, text=True, check=check,
            stdout=subprocess.PIPE if capture else None,
        ).stdout

    expected = {
        "dns.providers.digitalocean": pins.digitalocean,
        "dns.providers.cloudflare": pins.cloudflare,
    }
    try:
        version = caddy("version", capture=True).split(maxsplit=1)
        if not version or version[0] != pins.caddy:
            raise ValueError(f"Caddy: expected {pins.caddy}, got {version[0] if version else '<empty>'}")
        modules = {
            mod["module_name"]: mod.get("version")
            for mod in json.loads(caddy("list-modules", "--versions", "--json", "--skip-standard", capture=True))
        }
        mismatches = [
            f"{module}: expected {want}, got {modules.get(module) or '<missing version or module>'}"
            for module, want in expected.items() if modules.get(module) != want
        ]
        if mismatches:
            raise ValueError("\n".join(mismatches))
    except (ValueError, subprocess.CalledProcessError):
        caddy("build-info", check=False)
        raise

    for module, version in expected.items():
        provider = module.rsplit(".", 1)[1]
        fixture = (ROOT / "fixtures" / f"{provider}.Caddyfile").read_text()
        caddy("adapt", "--config", "-", "--adapter", "caddyfile", stdin=fixture, capture=True)
        print(f"{module} {version}: adapted offline")
    print(f"Caddy {pins.caddy} ({platform}): smoke passed")


def main():
    parser = argparse.ArgumentParser(description="Smoke-test a local Caddy DNS image without networking.")
    parser.add_argument("image")
    args = parser.parse_args()
    try:
        for platform in PLATFORMS:
            smoke(args.image, platform)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))


if __name__ == "__main__":
    main()
