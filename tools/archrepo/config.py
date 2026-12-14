"""packages.json: the repository name, its architectures and the packages to build."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

ARCHES = ("x86_64", "aarch64")

_REPO_KEYS = {"name", "arches"}
_PACKAGE_KEYS = {
    "id",
    "path",
    "arches",
    "always_rebuild",
    "keep_only_latest",
    "debug_packages",
    "extra_build_deps",
}


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Package:
    id: str
    path: Path
    arches: tuple[str, ...]
    # Build even when the release already has this version (the version check
    # cannot be trusted for this package).
    always_rebuild: bool = False
    # Publishing a new version deletes the release's older files of the package.
    keep_only_latest: bool = False
    # Keep makepkg's automatic -debug split packages.
    debug_packages: bool = False
    # Arch packages installed before makepkg, for recipes missing a makedepends.
    extra_build_deps: tuple[str, ...] = ()


@dataclass(frozen=True)
class Config:
    root: Path
    name: str
    packages: tuple[Package, ...]

    def package(self, package_id: str) -> Package:
        for package in self.packages:
            if package.id == package_id:
                return package
        raise ConfigError(f"unknown package: {package_id}")

    def for_arch(self, arch: str) -> list[Package]:
        return [p for p in self.packages if arch in p.arches]


def _expect(cond: bool, message: str) -> None:
    if not cond:
        raise ConfigError(message)


def _str_list(value: object, where: str) -> tuple[str, ...]:
    _expect(
        isinstance(value, list) and all(isinstance(v, str) and v for v in value),
        f"{where} must be a list of strings",
    )
    return tuple(value)  # type: ignore[arg-type]


def load(root: Path, file: Path | None = None) -> Config:
    path = file or root / "packages.json"
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        raise ConfigError(f"missing {path}") from None
    except json.JSONDecodeError as e:
        raise ConfigError(f"{path}: {e}") from None

    _expect(isinstance(data, dict), f"{path}: top level must be an object")
    _expect(set(data) <= {"repo", "packages"}, f"{path}: unknown keys {set(data) - {'repo', 'packages'}}")

    repo = data.get("repo")
    _expect(isinstance(repo, dict), "repo must be an object")
    unknown = set(repo) - _REPO_KEYS
    _expect(not unknown, f"repo: unknown keys {sorted(unknown)}")
    name = repo.get("name")
    _expect(isinstance(name, str) and name != "", "repo.name must be a non-empty string")
    default_arches = _str_list(repo.get("arches", ["x86_64"]), "repo.arches")

    entries = data.get("packages")
    _expect(isinstance(entries, list), "packages must be a list")

    packages: list[Package] = []
    seen: set[str] = set()
    for entry in entries:
        if isinstance(entry, str):
            entry = {"id": entry}
        _expect(isinstance(entry, dict), f"package entries must be strings or objects: {entry!r}")
        pid = entry.get("id")
        _expect(isinstance(pid, str) and pid != "", f"package entry without id: {entry!r}")
        unknown = set(entry) - _PACKAGE_KEYS
        _expect(not unknown, f"{pid}: unknown keys {sorted(unknown)}")
        _expect(pid not in seen, f"{pid}: listed twice")
        seen.add(pid)

        arches = _str_list(entry.get("arches", list(default_arches)), f"{pid}.arches")
        bad = set(arches) - set(ARCHES)
        _expect(not bad, f"{pid}: unsupported arches {sorted(bad)} (supported: {', '.join(ARCHES)})")

        flags = {}
        for key in ("always_rebuild", "keep_only_latest", "debug_packages"):
            value = entry.get(key, False)
            _expect(isinstance(value, bool), f"{pid}.{key} must be true or false")
            flags[key] = value

        packages.append(
            Package(
                id=pid,
                path=root / entry.get("path", f"packages/{pid}"),
                arches=arches,
                extra_build_deps=_str_list(entry.get("extra_build_deps", []), f"{pid}.extra_build_deps"),
                **flags,
            )
        )

    return Config(root=root, name=name, packages=tuple(packages))
