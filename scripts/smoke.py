import argparse
import json
import subprocess
import sys

from pins import DIGITALOCEAN_ADAPTER, DIGITALOCEAN_BACKEND, PLATFORMS, ROOT, load_pins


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

    build_info = None
    digitalocean = "dns.providers.digitalocean"
    cloudflare = "dns.providers.cloudflare"
    try:
        version = caddy("version", capture=True).split(maxsplit=1)
        if not version or version[0] != pins.caddy:
            raise ValueError(f"Caddy: expected {pins.caddy}, got {version[0] if version else '<empty>'}")
        modules = {
            mod["module_name"]: mod
            for mod in json.loads(caddy("list-modules", "--versions", "--json", "--skip-standard", capture=True))
        }
        mismatches = []
        if modules.get(digitalocean, {}).get("package_url") != DIGITALOCEAN_ADAPTER:
            mismatches.append(f"{digitalocean}: expected the local adapter")
        if modules.get(cloudflare, {}).get("version") != pins.cloudflare:
            mismatches.append(f"{cloudflare}: expected {pins.cloudflare}, got {modules.get(cloudflare, {}).get('version')}")
        build_info = caddy("build-info", capture=True)
        dependencies = {
            fields[1]: fields[2] for line in build_info.splitlines()
            if len(fields := line.split()) >= 3 and fields[0] == "dep"
        }
        if dependencies.get(DIGITALOCEAN_BACKEND) != pins.digitalocean:
            mismatches.append(f"{DIGITALOCEAN_BACKEND}: expected {pins.digitalocean}, got {dependencies.get(DIGITALOCEAN_BACKEND)}")
        if mismatches:
            raise ValueError("\n".join(mismatches))
    except (ValueError, subprocess.CalledProcessError):
        if build_info is not None:
            print(build_info, end="")
        else:
            caddy("build-info", check=False)
        raise

    for provider in ("digitalocean", "digitalocean-block", "cloudflare"):
        fixture = (ROOT / "fixtures" / f"{provider}.Caddyfile").read_text()
        caddy("adapt", "--config", "-", "--adapter", "caddyfile", stdin=fixture, capture=True)
        print(f"{provider}: adapted offline")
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
