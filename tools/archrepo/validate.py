"""Checks on packages.toml and the recipes, run in CI on every push."""

from __future__ import annotations

import re
import shutil
import subprocess

from . import srcinfo
from .config import ARCHES, Config
from .container import Engine
from .plan import PlanError, build_graph

# The repo keeps the Node/Bun ecosystem out of its builds.
_BANNED_DEPS = re.compile(r"^(bun|nodejs(-.*)?|npm|pnpm|yarn)$")
_BANNED_COMMANDS = re.compile(
    r"(^|[;&|\s])(bun|npm|pnpm|yarn|npx)(\s+(install|ci|add|exec|run|x|dlx|create|i)([^\w-]|$)|\s*$)"
    r"|(^|[;&|\s])node\s+|/usr/bin/node",
    re.IGNORECASE,
)
_SCANNED = ("PKGBUILD", "*.install", "*.hook", "*.sh", "*.py")


def check(config: Config) -> list[str]:
    errors: list[str] = []
    listed = {p.path.resolve() for p in config.packages}
    for d in sorted((config.root / "packages").iterdir()):
        if d.is_dir() and d.resolve() not in listed:
            errors.append(f"{d.relative_to(config.root)}: not listed in packages.toml")

    for package in config.packages:
        where = package.path.relative_to(config.root)
        if not (package.path / "PKGBUILD").is_file():
            errors.append(f"{where}: missing PKGBUILD")
            continue
        try:
            info = srcinfo.load(package.path)
        except (OSError, ValueError) as e:
            errors.append(str(e))
            continue
        for arch in ARCHES:
            for dep in info.depends(arch):
                if _BANNED_DEPS.match(dep):
                    errors.append(f"{where}: banned dependency {dep}")
        for pattern in _SCANNED:
            for file in sorted(package.path.glob(pattern)):
                for n, line in enumerate(file.read_text(errors="replace").splitlines(), 1):
                    if _BANNED_COMMANDS.search(line):
                        errors.append(f"{file.relative_to(config.root)}:{n}: banned command: {line.strip()}")

    if not errors:
        for arch in ARCHES:
            try:
                build_graph(config, arch)
            except (PlanError, ValueError) as e:
                errors.append(f"{arch}: {e}")
    return sorted(set(errors))


_PRINTSRCINFO = r"""
set -eu
uid=$(stat -c %u /packages)
getent passwd "$uid" >/dev/null || useradd -m -u "$uid" builder
user=$(getent passwd "$uid" | cut -d: -f1)
for d in "$@"; do
  echo "=== $d"
  ( cd "/packages/$d" && sudo -u "$user" env BUILDDIR=/tmp PKGDEST=/tmp SRCDEST=/tmp SRCPKGDEST=/tmp LOGDEST=/tmp makepkg --printsrcinfo )
done
"""


def check_srcinfo(config: Config, engine: Engine | None) -> list[str]:
    """Compare every .SRCINFO with what makepkg --printsrcinfo generates now."""
    errors = []
    packages = [p for p in config.packages if p.path.parent == config.root / "packages"]
    if shutil.which("makepkg"):
        generated = {}
        for p in packages:
            r = subprocess.run(["makepkg", "--printsrcinfo"], cwd=p.path, capture_output=True, text=True)
            generated[p.id] = r.stdout if r.returncode == 0 else None
    else:
        if engine is None:
            return ["makepkg is not installed and there is no container engine"]
        image = engine.builder_image("x86_64", refresh=False)
        cmd = engine.run_args("x86_64", image, mounts={config.root / "packages": "/packages:ro"},
                              env={}, as_host_user=False)
        r = subprocess.run([*cmd, "bash", "-c", _PRINTSRCINFO, "-", *(p.id for p in packages)],
                           capture_output=True, text=True)
        if r.returncode != 0:
            return [f"makepkg --printsrcinfo failed:\n{r.stderr[-2000:]}"]
        generated = {}
        for chunk in r.stdout.split("=== ")[1:]:
            name, _, body = chunk.partition("\n")
            generated[name] = body
    for p in packages:
        text = generated.get(p.id)
        if text is None:
            errors.append(f"{p.id}: makepkg --printsrcinfo failed")
        elif text.strip() != (p.path / ".SRCINFO").read_text().strip():
            errors.append(f"{p.id}: .SRCINFO is stale (run makepkg --printsrcinfo > .SRCINFO)")
    return errors

