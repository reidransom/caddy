import argparse
import json
import subprocess
import sys

from pins import PLATFORMS, ROOT, load_pins


def matches_module(package_url, module_path):
    return package_url == module_path or package_url.startswith(module_path + "/")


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
    nonstandard = []
    try:
        version = caddy("version", capture=True).split(maxsplit=1)
        if not version or version[0] != pins.caddy:
            raise ValueError(f"Caddy: expected {pins.caddy}, got {version[0] if version else '<empty>'}")
        nonstandard = json.loads(caddy("list-modules", "--versions", "--json", "--skip-standard", capture=True))
        build_info = caddy("build-info", capture=True)
        dependencies = {
            fields[1]: fields[2] for line in build_info.splitlines()
            if len(fields := line.split()) >= 3 and fields[0] == "dep"
        }
        mismatches = []
        for pin in pins.modules:
            registered = [mod for mod in nonstandard if matches_module(mod.get("package_url", ""), pin.module)]
            if pin.replacement is not None:
                if not registered:
                    mismatches.append(f"{pin.module}: expected a registered local module")
                continue
            if dependencies.get(pin.module) != pin.version:
                mismatches.append(f"{pin.module}: expected {pin.version}, got {dependencies.get(pin.module)}")
            for mod in registered:
                if mod.get("version") != pin.version:
                    mismatches.append(
                        f"{mod.get('module_name')}: expected {pin.version}, got {mod.get('version')}"
                    )
        if mismatches:
            raise ValueError("\n".join(mismatches))
    except (ValueError, subprocess.CalledProcessError):
        if build_info is not None:
            print(build_info, end="")
        else:
            caddy("build-info", check=False)
        raise

    registered_dns = {
        mod["module_name"].removeprefix("dns.providers.")
        for mod in nonstandard
        if mod.get("module_name", "").startswith("dns.providers.")
    }
    fixtures_dir = ROOT / "fixtures"
    if fixtures_dir.is_dir():
        for fixture_path in sorted(fixtures_dir.glob("*.Caddyfile")):
            provider = fixture_path.stem.split("-", 1)[0]
            if provider not in registered_dns:
                print(f"{fixture_path.stem}: skipped (dns.providers.{provider} not built)")
                continue
            caddy("adapt", "--config", "-", "--adapter", "caddyfile", stdin=fixture_path.read_text(encoding="utf-8"), capture=True)
            print(f"{fixture_path.stem}: adapted offline")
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
